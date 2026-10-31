import type { DocumentSourceItem } from '@ragbits/agui'
import { useOpenDocumentSource } from '../../registry'

/** A document cited by an answer; opening it never starts an agent turn. */
export function DocumentSourceBlock({ item }: { item: DocumentSourceItem }) {
    const open = useOpenDocumentSource()
    return open ? (
        <button
            type="button"
            className="agui-button agui-document-source"
            data-variant="light"
            data-size="sm"
            aria-haspopup="dialog"
            onClick={() => open(item)}
        >
            {item.title}
        </button>
    ) : (
        <span className="agui-document-source">{item.title}</span>
    )
}
