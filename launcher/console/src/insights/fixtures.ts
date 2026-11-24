/**
 * The normative Insights fixtures (`contract/insights/v1`), for tests and for pages developed
 * against the contract before every module answers it. Never shipped as live data.
 */
import scores from '../../../../contract/insights/v1/datasets/evaluations.scores.json'
import batchScores from '../../../../contract/insights/v1/datasets/evaluations.batch_scores.json'
import ratings from '../../../../contract/insights/v1/datasets/feedback.conversation_ratings.json'
import simulationRuns from '../../../../contract/insights/v1/datasets/simulations.runs.json'
import readiness from '../../../../contract/insights/v1/readiness.json'
import status from '../../../../contract/insights/v1/status.json'
import links from '../../../../contract/insights/v1/links.json'

export const DATASET_FIXTURES = {
    'evaluations.scores': scores,
    'evaluations.batch_scores': batchScores,
    'feedback.conversation_ratings': ratings,
    'simulations.runs': simulationRuns,
}
export const READINESS_FIXTURE = readiness
export const STATUS_FIXTURE = status
export const LINKS_FIXTURE = links
