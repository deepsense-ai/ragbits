/**
 * A transient notice at the foot of the widget — one line, self-dismissing, never blocking. A
 * control that is drawn but not yet wired says so through this rather than doing nothing, so the
 * layout can be judged before the feature exists.
 */
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'

const TOAST_MS = 2200

interface ToastApi {
    notify: (text: string) => void
}

const ToastContext = createContext<ToastApi>({ notify: () => {} })

/** The one way to raise a notice; a no-op outside a widget so a component stays renderable alone. */
export function useToast(): ToastApi {
    return useContext(ToastContext)
}

/** Provides `notify` to the subtree and renders the notice inside the widget root. */
export function ToastProvider({ children }: { children: ReactNode }) {
    const [text, setText] = useState<string | null>(null)
    // A fresh notify restarts the clock: the last message shown is the one that lingers.
    const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
    const notify = useCallback((next: string) => {
        setText(next)
        if (timer.current) clearTimeout(timer.current)
        timer.current = setTimeout(() => setText(null), TOAST_MS)
    }, [])
    useEffect(() => () => {
        if (timer.current) clearTimeout(timer.current)
    }, [])
    const api = useMemo(() => ({ notify }), [notify])
    return (
        <ToastContext.Provider value={api}>
            {children}
            <ToastHost text={text} />
        </ToastContext.Provider>
    )
}

function ToastHost({ text }: { text: string | null }) {
    return (
        <div className="agui-toast-host" aria-live="polite">
            {text !== null && (
                <div role="status" className="agui-toast">
                    {text}
                </div>
            )}
        </div>
    )
}
