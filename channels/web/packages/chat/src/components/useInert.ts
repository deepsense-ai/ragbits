import { useCallback } from 'react'

/**
 * A ref callback that makes its element `inert` while `inert` is true: it takes no clicks and
 * cannot be reached by keyboard or assistive technology. Set as a property, not a JSX attribute,
 * because React 18 drops a boolean `inert` prop and React 19 reads `inert=""` as false; the
 * property works under both.
 */
export function useInert<T extends HTMLElement>(inert: boolean) {
    return useCallback(
        (node: T | null) => {
            if (node) node.inert = inert
        },
        [inert]
    )
}
