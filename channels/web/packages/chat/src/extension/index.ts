/**
 * The shell an extension UI builds on — what `@ragbits/chat` hands a plugin beyond the
 * `ChatPluginUiContext` itself: the authed fetch, feature availability, workspace entries and
 * the drawer/panel/modal surfaces. See docs/features/extensions/plugin-ui.md.
 */
export {
    apiBase,
    AuthedFetchError,
    useAuthedFetch,
    useRequestScope,
    type AuthedFetch,
    type AuthedRequestInit,
} from './authedFetch'
export {
    featureAvailability,
    featureEnabled,
    useFeature,
    useFeatureAvailability,
    type Feature,
    type FeatureAvailability,
} from './features'
export {
    HeaderAction,
    HeaderActionPortal,
    WorkspaceItem,
    WorkspacePortal,
    workspaceSlot,
    type HeaderActionProps,
    type WorkspaceItemProps,
} from './workspace'
export {
    ShellSurface,
    ShellSurfaces,
    useCanOpen,
    useOpenRequest,
    useOpenSurface,
    type ShellSurfaceProps,
    type SurfaceKind,
} from './surfaces'
