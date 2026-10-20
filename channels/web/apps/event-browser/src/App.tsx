import { useSyncExternalStore } from 'react'
import { Sidebar } from './components/Sidebar'
import { CustomNamePage } from './pages/CustomNamePage'
import { EventTypePage } from './pages/EventTypePage'
import { OverviewPage } from './pages/OverviewPage'
import { ScenarioPage } from './pages/ScenarioPage'
import { SelectionPage } from './pages/SelectionPage'

function subscribeHash(callback: () => void) {
    window.addEventListener('hashchange', callback)
    return () => window.removeEventListener('hashchange', callback)
}

function useRoute(): string[] {
    const hash = useSyncExternalStore(
        subscribeHash,
        () => window.location.hash
    )
    return hash.replace(/^#\/?/, '').split('/').filter(Boolean)
}

export function App() {
    const route = useRoute()
    const [section, id] = route

    let page = <OverviewPage />
    if (section === 'events' && id) {
        page = <EventTypePage type={decodeURIComponent(id)} />
    } else if (section === 'custom' && id) {
        page = <CustomNamePage name={decodeURIComponent(id)} />
    } else if (section === 'selection') {
        page = <SelectionPage />
    } else if (section === 'scenarios' && id) {
        page = <ScenarioPage key={id} scenarioKey={decodeURIComponent(id)} />
    }

    return (
        <div className="min-h-dvh bg-paper font-sans text-[15px] text-ink antialiased">
            <div className="mx-auto flex w-full max-w-6xl flex-col lg:flex-row">
                <Sidebar route={route} />
                <main className="min-w-0 flex-1 px-4 py-8 sm:px-8 lg:py-10">
                    {page}
                </main>
            </div>
        </div>
    )
}
