/**
 * The sources the console's analytics page reads, in the order their tables and default panels
 * appear. The only place that names them: the dashboard engine takes this list and knows none.
 */
import { datasetSource } from './datasets'
import { nativeSource } from './nativeSource'
import type { AnalyticsSource } from './sources'

export const DEFAULT_SOURCES: readonly AnalyticsSource[] = [nativeSource, datasetSource]
