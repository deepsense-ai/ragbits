/**
 * The sources the console's analytics page reads, in the order their tables and default panels
 * appear. The only place that names them: the dashboard engine takes this list and knows none.
 *
 * Native first, then the application's configured datasets — which is also where an application's
 * historical tables now arrive, under the retired keys their datasets declare.
 */
import { datasetSource } from './datasets'
import { nativeSource } from './nativeSource'
import type { AnalyticsSource } from './sources'

export const DEFAULT_SOURCES: readonly AnalyticsSource[] = [nativeSource, datasetSource]
