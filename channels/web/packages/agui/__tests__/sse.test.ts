import { describe, expect, it } from 'vitest'
import { SseParser } from '../src/sse'

describe('SseParser', () => {
    it('parses complete frames', () => {
        const parser = new SseParser()
        expect(parser.push('data: {"a":1}\n\ndata: {"b":2}\n\n')).toEqual([
            '{"a":1}',
            '{"b":2}',
        ])
    })

    it('handles frames split across arbitrary chunk boundaries', () => {
        const parser = new SseParser()
        const stream = 'data: {"type":"TEXT_MESSAGE_CONTENT","delta":"hi"}\n\n'
        const collected: string[] = []
        for (const char of stream) collected.push(...parser.push(char))
        expect(collected).toEqual([
            '{"type":"TEXT_MESSAGE_CONTENT","delta":"hi"}',
        ])
    })

    it('handles CRLF line endings', () => {
        const parser = new SseParser()
        expect(parser.push('data: {"a":1}\r\n\r\n')).toEqual(['{"a":1}'])
    })

    it('joins multi-line data fields with newlines', () => {
        const parser = new SseParser()
        expect(parser.push('data: line1\ndata: line2\n\n')).toEqual([
            'line1\nline2',
        ])
    })

    it('ignores comments and non-data fields', () => {
        const parser = new SseParser()
        expect(
            parser.push(': keep-alive\n\nevent: message\nid: 4\n\n')
        ).toEqual([])
        expect(
            parser.push('event: message\nid: 5\ndata: {"a":1}\n\n')
        ).toEqual(['{"a":1}'])
    })

    it('flushes an unterminated trailing frame on end()', () => {
        const parser = new SseParser()
        expect(parser.push('data: {"a":1}')).toEqual([])
        expect(parser.end()).toEqual(['{"a":1}'])
        expect(parser.end()).toEqual([])
    })
})
