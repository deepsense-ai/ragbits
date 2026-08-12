import { describe, expect, it } from 'vitest'
import { pulseEndpoint } from './pulse'

describe('pulseEndpoint', () => {
    it('accepts the announced same-project path', () => {
        expect(pulseEndpoint({ features: { analytics: { pulse: { endpoint: '/api/analytics/pulse' } } } })).toBe(
            '/api/analytics/pulse'
        )
    })

    it('rejects anything that could leave the project origin', () => {
        expect(pulseEndpoint({ features: { analytics: { pulse: { endpoint: '//evil.example/x' } } } })).toBeNull()
        expect(pulseEndpoint({ features: { analytics: { pulse: { endpoint: 'https://evil.example' } } } })).toBeNull()
    })

    it('is null when the project announced nothing', () => {
        expect(pulseEndpoint(null)).toBeNull()
        expect(pulseEndpoint(undefined)).toBeNull()
        expect(pulseEndpoint({})).toBeNull()
        expect(pulseEndpoint({ features: { analytics: {} } })).toBeNull()
        expect(pulseEndpoint({ features: { analytics: { pulse: { endpoint: 42 } } } })).toBeNull()
    })
})
