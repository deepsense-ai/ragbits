/**
 * The sources the console's analytics page reads, in the order their tables and default panels
 * appear. The only place that names them: the dashboard engine takes this list and knows none.
 *
 * Native first and the historical/channel compatibility adapter second, which is the order the
 * shipped layout has always had; configured application datasets follow.
 */
import { businessSource } from '../businessAnalytics/source'
import { datasetSource } from './datasets'
import { nativeSource } from './nativeSource'
import type { AnalyticsSource } from './sources'

export const DEFAULT_SOURCES: readonly AnalyticsSource[] = [nativeSource, businessSource, datasetSource]
