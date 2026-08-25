/**
 * The project card's actions menu — the entry point that lets an operator open user access *without
 * leaving the project list*.
 *
 * User access already opens in a right-hand drawer over whatever is on screen. The gap this closes is
 * how you reach it: the only trigger used to live inside a project's detail page, so getting there
 * meant navigating off the overview and losing its scroll position and whatever the operator had
 * narrowed the list down to. Opening the same drawer from the card keeps the list mounted behind it.
 *
 * The card is itself a `role="button"` that navigates on click, so the two assertions that matter are
 * that the menu does not trigger it, and that choosing "Manage user access" does not navigate either.
 * These mount the real `CardMenu`, so the wiring under test is the wiring that ships.
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { CardMenu } from './CardMenu'

afterEach(cleanup)

/** The card as `main.tsx` renders it: a navigating `role="button"` with the real menu inside. */
function Card({ onManageAccess, openProject }: { onManageAccess: (n: string) => void; openProject: (n: string) => void }) {
    const [menuFor, setMenuFor] = useState('')
    return (
        <article className="project" role="button" tabIndex={0} onClick={() => openProject('travel')}>
            <CardMenu
                project="travel"
                open={menuFor === 'travel'}
                onToggle={() => setMenuFor(menuFor === 'travel' ? '' : 'travel')}
                onManageAccess={() => { setMenuFor(''); onManageAccess('travel') }}
                onOpenProject={() => { setMenuFor(''); openProject('travel') }}
            />
            <h3>travel</h3>
        </article>
    )
}

describe('the project card actions menu', () => {
    it('opens user access without navigating away from the list', () => {
        const onManageAccess = vi.fn()
        const openProject = vi.fn()
        render(<Card onManageAccess={onManageAccess} openProject={openProject} />)

        fireEvent.click(screen.getByRole('button', { name: 'Actions for travel' }))
        fireEvent.click(screen.getByRole('menuitem', { name: 'Manage user access' }))

        expect(onManageAccess).toHaveBeenCalledWith('travel')
        // The whole point: no navigation, so the overview stays mounted with its scroll and
        // whatever the operator had narrowed the list down to.
        expect(openProject).not.toHaveBeenCalled()
    })

    it('does not let a click on the menu trigger the card underneath it', () => {
        const openProject = vi.fn()
        render(<Card onManageAccess={vi.fn()} openProject={openProject} />)

        // The card is a role="button" that navigates; without stopPropagation, merely opening the
        // menu would send the operator to the detail page.
        fireEvent.click(screen.getByRole('button', { name: 'Actions for travel' }))

        expect(screen.getByRole('menu')).toBeInTheDocument()
        expect(openProject).not.toHaveBeenCalled()
    })

    it('closes on an outside pointer and on Escape, not only on selection', () => {
        render(<Card onManageAccess={vi.fn()} openProject={vi.fn()} />)
        const kebab = screen.getByRole('button', { name: 'Actions for travel' })

        fireEvent.click(kebab)
        // A popover that survives a click elsewhere is how an operator acts on the wrong project.
        fireEvent.pointerDown(document.body)
        expect(screen.queryByRole('menu')).not.toBeInTheDocument()

        fireEvent.click(kebab)
        fireEvent.keyDown(document, { key: 'Escape' })
        expect(screen.queryByRole('menu')).not.toBeInTheDocument()
    })

    it('still offers the detail page, since the menu replaces nothing', () => {
        const openProject = vi.fn()
        render(<Card onManageAccess={vi.fn()} openProject={openProject} />)

        fireEvent.click(screen.getByRole('button', { name: 'Actions for travel' }))
        fireEvent.click(screen.getByRole('menuitem', { name: 'View project details' }))

        expect(openProject).toHaveBeenCalledWith('travel')
    })
})
