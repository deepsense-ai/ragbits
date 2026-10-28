/**
 * What users reported, across every project the record holds.
 *
 * One request, answered by the launcher: it merges every project, applies the filters and hands
 * back one page plus the size of the set that page is a page of. The console cannot do that job —
 * a page of each project's reports is not a page of the listing, and a filter applied to answers
 * that already arrived can only hide rows, never find the ones that did not fit. A project that
 * could not be read comes back as a notice beside the rows that did.
 */

import type { TimeRange } from "../console/timeRange";

/** One thing a user said, as the launcher's route serves it: a filed report or a rated message. */
export interface Report {
  /** `report` (filed from the widget) or `rating` (a thumb on one message). */
  source: string;
  /** Unique within its source — a report id, or `conversation/message` for a rating. */
  id: string;
  tenant_id: string;
  /** `bug`, `feedback`, `thumbs-up`, `thumbs-down`. */
  kind: string | null;
  /**
   * Where the report stands: the launcher's triage record where an operator has moved it, the
   * project's own column where nobody has (ADR 0146). `null` for a rating, which has no lifecycle.
   */
  status: string | null;
  description: string | null;
  category: string | null;
  user_id: string | null;
  conversation_id: string | null;
  message_id: string | null;
  /**
   * The filer's answer to "let the team read this conversation". `null` means nobody was asked,
   * which is the case for a rating — not the same as having been asked and declined.
   */
  include_conversation: boolean | null;
  /**
   * How many messages the filer chose to share instead of the whole conversation (ADR 0180); 0 or
   * absent is no selection. A project on an older revision does not send it.
   */
  selected_message_count?: number;
  /**
   * The conversation the reviewers were given in place of the source when messages were selected
   * (ADR 0185); `null` or absent once it was taken back or when nothing was selected.
   */
  excerpt_conversation_id?: string | null;
  diagnostics: Record<string, unknown> | null;
  created_at: string | null;
  updated_at: string | null;
  /** Present only once somebody has moved this report: who did it, when, and why. */
  triage?: Triage | null;
}

/** One triage decision, as the launcher stores and serves it. */
export interface Triage {
  status: string;
  note: string;
  updated_at: string;
  updated_by: string;
}

/** The five states a report moves through. The order is the launcher's `STATUSES`, which is the
 *  order the queue is worked in: three open states, then the two ways a report leaves it. */
export type Status = "new" | "accepted" | "in-progress" | "done" | "declined";

export const STATUSES: { value: Status; label: string }[] = [
  { value: "new", label: "new" },
  { value: "accepted", label: "accepted" },
  { value: "in-progress", label: "in progress" },
  { value: "done", label: "done" },
  { value: "declined", label: "declined" },
];

/** How a lifecycle value reads in the UI. An unknown one — a status written by a newer launcher —
 *  is shown as it came rather than hidden, which is the honest way to say "not one of ours". */
export function statusLabel(status: string | null): string {
  return STATUSES.find((option) => option.value === status)?.label ?? status ?? "—";
}

/** Where a triage decision is written. The launcher's own record — never the project's (ADR 0146). */
export const TRIAGE_ROUTE = "/ragbits/api/console/reports/triage";

/** The body that moves one report. All three parts of its address travel, because a report id is
 *  unique only within one tenant of one project. */
export function triageBody(
  report: ReportRow,
  status: Status,
  note: string,
): Record<string, string> {
  return {
    project: report.project,
    tenant_id: report.tenant_id,
    report_id: report.id,
    status,
    note,
  };
}

/** A report with the project it came from — the table's row. */
export type ReportRow = Report & { project: string };

/** One page of the listing, as the launcher serves it. */
export interface ReportsListing {
  reports: ReportRow[];
  /** How many reports match the filters — not how many this page carries. */
  total: number;
  offset: number;
  limit: number;
  /** Projects that could not be read, or that hold no reporting tables, in the operator's words. */
  notices: string[];
  /** `false` when no project has the reporting extensions at all — not the same as no reports. */
  installed: boolean;
}

/** How many rows one page shows. Matches the launcher's own default. */
export const PAGE_SIZE = 50;

/**
 * The listing request: the kinds, the window and the page, all of them the launcher's business.
 *
 * `kinds` is sent only once it is a real selection. Every chip on is the absence of a filter, not a
 * match on the four, so that the record's own kinds — a rating that is neither up nor down — are
 * not dropped by a filter nobody set. Nothing selected sends an empty list, which is a filter that
 * matches nothing, because that is what the operator asked for.
 */
export function reportsEndpoint(
  kinds: ReadonlySet<ReportKind>,
  range: TimeRange,
  offset: number,
): string {
  const query = new URLSearchParams({
    offset: String(offset),
    limit: String(PAGE_SIZE),
    tz: String(-new Date().getTimezoneOffset()),
  });
  if (kinds.size < ALL_KINDS.size) query.set("kinds", [...kinds].join(","));
  if (range.from) query.set("from", range.from);
  if (range.to) query.set("to", range.to);
  if (range.fromHour) query.set("from_hour", range.fromHour);
  if (range.toHour) query.set("to_hour", range.toHour);
  return `/api/console/reports?${query}`;
}

/**
 * Whether this report's conversation may be offered as a link.
 *
 * `include_conversation` is the filer's own "let the team read this", and an erasure forces it
 * false while nulling the id — so a scrubbed report links nowhere. It is a hint about what the
 * filer wanted, not the authorization: the operator's role is that (ADR 0062). Showing a link
 * against a report whose filer declined would put the console at odds with what they were asked.
 *
 * A filer who selected messages shared part of the conversation, and a link to the source would
 * present that as the whole of it, so a selection offers none (ADR 0180). An administrator can
 * still find the conversation in the index (ADR 0062).
 */
export function reportOpensConversation(report: ReportRow): boolean {
  if (!report.conversation_id || !report.tenant_id) return false;
  if (selectedMessages(report) > 0) return false;
  // Only an explicit yes opens it. Filing a report puts the question to the person — "let the
  // team read this conversation" — and rating a message never does, so a thumb carries no answer
  // and the console does not supply one on their behalf. An operator who needs that conversation
  // can still find it in the index; what they do not get here is a link implying consent.
  return report.include_conversation === true;
}

/**
 * The excerpt of a selection, as a link target: what the filer shared in place of the conversation.
 * The id is only ever set when the filer consented to share a selection, and cleared when they take
 * the excerpt back, so it is its own gate. It does not also ask for the selection and the consent:
 * erasing the source clears both from the row (ADR 0180) while the excerpt, and the reviewers'
 * access to it, outlive the source (ADR 0185).
 */
export function reportExcerptId(report: ReportRow): string | null {
  if (!report.tenant_id) return null;
  return report.excerpt_conversation_id ?? null;
}

/** How many messages the filer selected to share; 0 when they shared none in particular. */
export function selectedMessages(report: ReportRow): number {
  return report.selected_message_count ?? 0;
}

/** What a row's link says, for a row that has one: the conversation, or the excerpt of a selection
 *  — whose count is gone once erasing the source scrubbed it from the row (ADR 0185). */
export function reportLinkLabel(report: ReportRow): string {
  if (reportOpensConversation(report)) return "open the conversation →";
  const selected = selectedMessages(report);
  if (selected === 0) return "open the shared excerpt →";
  return `open the ${selected} shared ${selected === 1 ? "message" : "messages"} →`;
}

/** Why a row offers no link: a refusal, a selection, a question never put, or nothing to link to. */
export function noLinkReason(report: ReportRow): string {
  if (!report.conversation_id) return "filed without one";
  const selected = selectedMessages(report);
  if (report.include_conversation === true && selected > 0) {
    return `${selected} ${selected === 1 ? "message" : "messages"} selected`;
  }
  if (report.include_conversation === false) return "not shared by the filer";
  return "not offered for review";
}

/** The kinds the table filters by. Each is a chip that toggles on its own, so "bugs and thumbs
 *  down" is one selection rather than two visits; `all` is not a kind, it is the button that turns
 *  every chip back on. */
export type ReportKind = "bug" | "feedback" | "thumbs-up" | "thumbs-down";

export const KIND_FILTERS: { value: ReportKind; label: string }[] = [
  { value: "bug", label: "bug" },
  { value: "feedback", label: "feedback" },
  { value: "thumbs-up", label: "👍 up" },
  { value: "thumbs-down", label: "👎 down" },
];

/** Everything on — where the page starts, because a listing that hides rows before anybody asked
 *  it to is a listing an operator has to be told about. */
export const ALL_KINDS: ReadonlySet<ReportKind> = new Set(
  KIND_FILTERS.map((option) => option.value),
);

/** One chip's click: on becomes off, off becomes on. */
export function toggleKind(
  selected: ReadonlySet<ReportKind>,
  kind: ReportKind,
): Set<ReportKind> {
  const next = new Set(selected);
  if (!next.delete(kind)) next.add(kind);
  return next;
}
