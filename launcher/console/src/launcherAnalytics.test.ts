import { describe, expect, it } from 'vitest'
import { analyticsPath } from './launcherAnalytics'

describe('analyticsPath', () => {
    it('addresses the launcher, not the project proxy path', () => {
        expect(analyticsPath('travel', 'facts')).toBe('/api/agents/travel/analytics/facts')
        expect(analyticsPath('travel', 'pulse')).toBe('/api/agents/travel/analytics/pulse')
    })

    it('escapes a project name that would otherwise change the path', () => {
        expect(analyticsPath('a/b', 'pulse')).toBe('/api/agents/a%2Fb/analytics/pulse')
    })
})
