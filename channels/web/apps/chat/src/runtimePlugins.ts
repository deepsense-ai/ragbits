import * as react from 'react'
import * as jsx from 'react/jsx-runtime'
import * as dom from 'react-dom'
import * as agui from '@ragbits/agui'
import * as components from '@ragbits/agui-react'
import * as chat from '@ragbits/chat'

// Only the stock application opts in. Embedding a widget must never grant its API
// server permission to execute code in the enclosing product.
const loads = new Map<string, Promise<chat.ChatPlugin>>()

export function moduleBase(base: string, id: string, digest: string): string {
    if (!/^[a-z][a-z0-9_]*$/.test(id) || !/^[a-f0-9]{64}$/.test(digest)) {
        throw new Error('Invalid runtime plugin identifier')
    }
    const url = new URL(base.replace(/\/$/, '') + '/api/ui-modules/', document.baseURI)
    if (url.origin !== location.origin || url.search || url.hash) {
        throw new Error('Runtime plugins require a same-origin API')
    }
    return new URL(id + '/' + digest + '/', url).href
}

async function load(url: string, id: string, css: boolean): Promise<chat.ChatPlugin> {
    const { default: plugin } = await import(/* @vite-ignore */ url + 'index.js')
    if (plugin?.name !== id) throw new Error('Unexpected plugin export for ' + id)
    if (css) {
        await new Promise<void>((resolve, reject) => {
            const link = document.createElement('link')
            link.rel = 'stylesheet'
            link.href = url + 'style.css'
            link.onload = () => resolve()
            link.onerror = () => {
                link.remove()
                reject(new Error('Cannot load stylesheet for ' + id))
            }
            document.head.append(link)
        })
    }
    return plugin
}

export async function preparePlugins(config: agui.UiConfig, base: string) {
    const modules = config.modules
    if (!modules) return
    const names = config.plugins.filter(id => Object.hasOwn(modules, id))
    if (new URL(base || '.', document.baseURI).origin !== location.origin) {
        // Keep supporting explicitly configured remote APIs with locally bundled plugins.
        if (names.every(chat.hasChatPlugin)) return
        throw new Error('Runtime plugins require a same-origin API')
    }
    // Module factories resolve these singletons when the browser evaluates the entry.
    Object.assign(globalThis, { __ragbitsV1: Object.freeze({ react, jsx, dom, agui, components, chat }) })
    const plugins = await Promise.all(names.map(id => {
        const entry = modules[id]
        if (entry?.apiVersion !== 1 || typeof entry.digest !== 'string' || typeof entry.css !== 'boolean') {
            throw new Error('Incompatible UI module for ' + id)
        }
        const url = moduleBase(base, id, entry.digest)
        let pending = loads.get(url)
        if (!pending) {
            pending = load(url, id, entry.css).catch(error => {
                loads.delete(url)
                throw error
            })
            loads.set(url, pending)
        }
        return pending
    }))
    for (const plugin of plugins) chat.registerChatPlugin(plugin)
}
