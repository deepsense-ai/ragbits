/**
 * Minimal SSE frame parser for AG-UI streams.
 *
 * The AG-UI encoder emits `data: <json>\n\n` frames; this parser is tolerant of
 * CRLF line endings, multi-line data fields, comment lines and unknown fields.
 * It is a pure incremental parser so it can be unit-tested without a network.
 */

export class SseParser {
    private buffer = ''

    /**
     * Feed a chunk of the stream; returns the `data` payloads of every frame
     * completed by this chunk.
     */
    push(chunk: string): string[] {
        this.buffer += chunk
        const frames: string[] = []
        let boundary: number
        // A frame ends at a blank line (\n\n or \r\n\r\n).
        while ((boundary = this.buffer.search(/\r?\n\r?\n/)) !== -1) {
            const rawFrame = this.buffer.slice(0, boundary)
            this.buffer = this.buffer.slice(boundary).replace(/^\r?\n\r?\n/, '')
            const data = SseParser.dataOf(rawFrame)
            if (data !== null) frames.push(data)
        }
        return frames
    }

    /** Flush any trailing frame that was not terminated by a blank line. */
    end(): string[] {
        const rest = this.buffer
        this.buffer = ''
        if (!rest.trim()) return []
        const data = SseParser.dataOf(rest)
        return data === null ? [] : [data]
    }

    private static dataOf(frame: string): string | null {
        const dataLines = frame
            .split(/\r?\n/)
            .filter((line) => line.startsWith('data:'))
            .map((line) => line.slice(5).replace(/^ /, ''))
        if (dataLines.length === 0) return null
        return dataLines.join('\n')
    }
}
