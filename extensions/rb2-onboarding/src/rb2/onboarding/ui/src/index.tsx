/**
 * The onboarding extension's frontend plugin (ADR 0149): *Take a tour* and *What's new* workspace
 * entries, the guided tour, and the release-notes drawer.
 *
 * Lives with the extension that owns the `/api/onboarding/*` routes; `ragbits-ui build` compiles it
 * into the app bundle, and the server enables it by listing `onboarding` in `ui.plugins`. It renders
 * nothing until the application declares a feature — `features.onboarding` is `{}` otherwise.
 */
import type { ChatPlugin } from '@ragbits/chat'
import { OnboardingUi } from './Onboarding'

const onboarding: ChatPlugin = {
    name: 'onboarding',
    Ui: OnboardingUi,
}

export default onboarding
