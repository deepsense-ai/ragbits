/**
 * A project card's actions menu — and the reason it exists: reaching user access without leaving the
 * project list.
 *
 * User access opens in a right-hand drawer over whatever is on screen, so it never needed a page of
 * its own. What it needed was a trigger reachable from the overview. The only one used to sit inside
 * a project's *detail* page, so an operator adjusting one user first navigated off the list — losing
 * its scroll position and whatever they had narrowed it down to, to do something the drawer was
 * specifically designed not to cost them.
 *
 * The card is itself a `role="button"` that navigates on click, so this stops propagation: without
 * that, merely opening the menu would send the operator to the page they were trying to stay off.
 *
 * `open` is owned by the list rather than by each menu, so only one card's menu is ever open.
 */
import { useEffect } from 'react'

export function CardMenu({
    project,
    open,
    onToggle,
    onManageAccess,
    onOpenProject,
}: {
    project: string
    open: boolean
    onToggle: () => void
    onManageAccess: () => void
    onOpenProject: () => void
}) {
    useEffect(() => {
        if (!open) return
        // A popover that outlives the pointer is how an operator ends up acting on the wrong project.
        const away = (event: Event) => {
            if (!(event.target as HTMLElement).closest?.('.cardMenu')) onToggle()
        }
        const onKey = (event: KeyboardEvent) => {
            if (event.key === 'Escape') onToggle()
        }
        addEventListener('pointerdown', away)
        addEventListener('keydown', onKey)
        return () => {
            removeEventListener('pointerdown', away)
            removeEventListener('keydown', onKey)
        }
    }, [open, onToggle])

    return (
        <div className="cardMenu" onClick={(event) => event.stopPropagation()} onKeyDown={(event) => event.stopPropagation()}>
            <button
                className="kebab"
                aria-haspopup="menu"
                aria-label={`Actions for ${project}`}
                aria-expanded={open}
                onClick={onToggle}
            >
                {/* Three elements, not an SVG: nothing to scale and nothing sitting on a text baseline. */}
                <i />
                <i />
                <i />
            </button>
            {open && (
                <div className="menuPop" role="menu">
                    <button role="menuitem" onClick={onManageAccess}>
                        Manage user access
                    </button>
                    <button role="menuitem" onClick={onOpenProject}>
                        View project details
                    </button>
                </div>
            )}
        </div>
    )
}
