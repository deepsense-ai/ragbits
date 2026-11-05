/**
 * Where the search plugin's way in lives: the header's centre slot while the widget mounts it,
 * the workspace list (rail foot / overflow menu) otherwise — never both at once — and Ctrl/Cmd+K
 * opening the palette either way.
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ChatPluginUiContext } from '@ragbits/chat'
import plugin from '../src/index'

afterEach(cleanup)

beforeEach(() => {
    vi.stubGlobal(
        'fetch',
        vi.fn(async () => new Response(JSON.stringify({ conversations: [] }), { status: 200 }))
    )
})
afterEach(() => vi.unstubAllGlobals())

function ctxWith(slots: Partial<ChatPluginUiContext['slots']>): ChatPluginUiContext {
    return {
        apiUrl: 'http://api.test',
        variant: 'full',
        store: { getState: () => ({ conversation: { threadId: null } }) } as unknown as ChatPluginUiContext['store'],
        uiConfig: {} as ChatPluginUiContext['uiConfig'],
        featureConfig: { enabled: true, conversation_limit: 50 },
        readOnly: false,
        sharedWithMe: false,
        openedConversation: null,
        slots: { headerActions: null, headerCenter: null, sidebar: null, menu: null, composerAbove: null, dock: null, ...slots },
        setFeedback: () => {},
        setSlashCommands: () => {},
        onAuthError: () => {},
        shell: {} as ChatPluginUiContext['shell'],
        openConversation: async () => true,
    }
}

const Ui = plugin.Ui!

describe('search plugin placement', () => {
    it('renders the trigger in the header centre and no workspace entry', () => {
        const headerCenter = document.createElement('div')
        const sidebar = document.createElement('div')
        document.body.append(headerCenter, sidebar)
        render(<Ui ctx={ctxWith({ headerCenter, sidebar })} />)
        expect(headerCenter).toContainElement(screen.getByTestId('search-trigger'))
        expect(sidebar).toBeEmptyDOMElement()
        fireEvent.click(screen.getByTestId('search-trigger'))
        expect(screen.getByTestId('conversation-search')).toBeInTheDocument()
    })

    it("prefers the rail's navigation slot over the header centre", () => {
        const navigation = document.createElement('div')
        const headerCenter = document.createElement('div')
        document.body.append(navigation, headerCenter)
        render(<Ui ctx={ctxWith({ navigation, headerCenter })} />)
        expect(navigation).toContainElement(screen.getByTestId('search-trigger'))
        expect(headerCenter).toBeEmptyDOMElement()
    })

    it('falls back to a workspace entry in the rail, then the menu, without a centre slot', () => {
        const menu = document.createElement('div')
        document.body.append(menu)
        render(<Ui ctx={ctxWith({ menu })} />)
        expect(menu).toContainElement(screen.getByTestId('search-workspace-entry'))
        expect(screen.getByTestId('search-workspace-entry')).toHaveClass('agui-workspace-item')
        expect(screen.queryByTestId('search-trigger')).toBeNull()
    })

    it('opens the palette on Ctrl+K whichever way in is mounted', () => {
        render(<Ui ctx={ctxWith({})} />)
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true })
        expect(screen.getByTestId('conversation-search')).toBeInTheDocument()
    })

    it('offers the rows of a searchable section by title, and not those of any other section', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async () =>
                new Response(
                    JSON.stringify({
                        conversations: [{ conversation_id: 'c1', title: 'Plain chat' }],
                        sections: [
                            { id: 'reports', title: 'Reports', searchable: true, conversations: [{ conversation_id: 'r1', title: 'Report on Warsaw' }] },
                            { id: 'hidden', title: 'Hidden', conversations: [{ conversation_id: 'h1', title: 'Hidden Warsaw' }] },
                        ],
                    }),
                    { status: 200 }
                )
            )
        )
        render(<Ui ctx={ctxWith({})} />)
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true })

        expect(await screen.findByText('Report on Warsaw')).toBeInTheDocument()
        expect(screen.getByText('Plain chat')).toBeInTheDocument()
        expect(screen.queryByText('Hidden Warsaw')).toBeNull()
    })

    it('offers titles from the widget listing, which carries the titles the sidebar shows', async () => {
        const listConversations = vi.fn(async () => ({
            conversations: [
                {
                    conversationId: 'c1',
                    title: 'Kept title from this browser',
                    sdk: null,
                    status: null,
                    createdAt: null,
                    updatedAt: null,
                    owned: true,
                    sharedBy: null,
                },
            ],
            sections: [],
        }))
        render(<Ui ctx={{ ...ctxWith({}), listConversations } as ChatPluginUiContext} />)
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true })
        expect(await screen.findByText('Kept title from this browser')).toBeInTheDocument()
        expect(fetch).not.toHaveBeenCalled()
    })

    it('renders nothing while the feature is off', () => {
        const headerCenter = document.createElement('div')
        document.body.append(headerCenter)
        render(<Ui ctx={{ ...ctxWith({ headerCenter }), featureConfig: undefined }} />)
        expect(headerCenter).toBeEmptyDOMElement()
    })
})
