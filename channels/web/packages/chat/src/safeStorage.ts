/** `localStorage` throws (`SecurityError`) inside a sandboxed iframe without `allow-same-origin`;
 *  a preference read/write must degrade to "no preference" rather than crash the widget on mount. */
export const safeStorage = {
    get(key: string): string | null {
        try {
            return localStorage.getItem(key)
        } catch {
            return null
        }
    },
    set(key: string, value: string): void {
        try {
            localStorage.setItem(key, value)
        } catch {
            /* sandboxed / storage disabled — preferences just don't persist */
        }
    },
    remove(key: string): void {
        try {
            localStorage.removeItem(key)
        } catch {
            /* same: nothing was persisted, so there is nothing to forget */
        }
    },
}
