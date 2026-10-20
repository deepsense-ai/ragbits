/**
 * The conversation index: which projects the record can answer for, and what one of them holds.
 *
 * Separate from `conversationState` because it answers a different question. That module is about
 * *one* conversation — how to address it and what to say when its content is gone. This one is
 * about finding a conversation at all, which until now the console could not do: the only ids it
 * ever showed were the one the pulse happened to mention and the ones an analytics row listed.
 */

import { pageSummary as summary } from "../console/format";
import type { TimeRange } from "../console/timeRange";

/** A project the launcher's own copy holds something for. */
export interface ProjectRow {
  name: string;
  /**
   * Whether the launcher still has it registered. `false` means the project was deleted and its
   * record outlived it — the conversations are readable, nothing runs, and the list says so
   * rather than hiding them.
   */
  registered: boolean;
}

/** One row of a project's conversation index. */
export interface ConversationRow {
  conversation_id: string;
  tenant_id: string;
  title: string | null;
  sdk: string | null;
  /** The channel the conversation was started through (`web`, `slack`); null on rows older than the field. */
  channel: string | null;
  status: string | null;
  user_id: string | null;
  /** The person behind `user_id`, as the project's host resolved it from its own directory. Either
   *  may be absent: a directory row can carry a name, an address or neither, and an id with no row
   *  at all — an embed token, the no-auth development principal — has both absent. Absent entirely
   *  for an operator who may not read the directory, which is a permission and not a bug. */
  user_name?: string | null;
  user_email?: string | null;
  created_at: string | null;
  updated_at: string | null;
  /** What the record knows about its own transcript: `erased`, `purged`, or `readable` when it
   *  records neither. Never a guess about a conversation this listing did not open — see below. */
  content: string;
}

export interface ConversationListing {
  conversations: ConversationRow[];
  /** How many conversations match the filters — not how many this page carries. */
  total: number;
  offset: number;
  limit: number;
}

/** How many rows one page shows. Matches the launcher's own default. */
export const PAGE_SIZE = 50;

export function projectsEndpoint(): string {
  return "/api/console/projects";
}

/**
 * The index request: the filters and the page, all of them the launcher's business.
 *
 * They travel to the launcher rather than being applied to the answer because the launcher is the
 * only side that can see the whole record. Narrowing a page after it arrives can only hide rows
 * that were already sent, which turns "nothing in April" and "April did not fit on this page" into
 * the same empty table.
 */
export function conversationsEndpoint(
  project: string,
  range: TimeRange,
  search: string,
  offset: number,
): string {
  const query = new URLSearchParams({
    offset: String(offset),
    limit: String(PAGE_SIZE),
    // The launcher stores UTC and the operator reads their own clock; this is what lets "the
    // 20th" mean the day their screen showed them.
    tz: String(-new Date().getTimezoneOffset()),
  });
  if (search.trim()) query.set("search", search.trim());
  if (range.from) query.set("from", range.from);
  if (range.to) query.set("to", range.to);
  if (range.fromHour) query.set("from_hour", range.fromHour);
  if (range.toHour) query.set("to_hour", range.toHour);
  return `/api/agents/${encodeURIComponent(project)}/conversations?${query}`;
}

/** What the page footer says about where the operator is: "1–50 of 1,284", or nothing to say. */
export function pageSummary(listing: ConversationListing): string {
  return summary(listing.offset, listing.conversations.length, listing.total);
}

/**
 * What to show in the index's state column.
 *
 * The listing reads registry rows only, so it can report a removal the row recorded and knows
 * nothing about the rest — `unknown` means "open it and see", not "empty". Saying "readable" here
 * would be a claim this list did not check, and the one conversation it got wrong would be the one
 * an operator opened to find blank.
 *
 * An erased conversation is one of the rows that stays: the erase command leaves a gravestone in
 * the record (ADR 0063), so the row is here, marked, holding nothing.
 */
export function contentLabel(content: string): string {
  switch (content) {
    case "readable":
      return "readable";
    case "purged":
      return "messages removed";
    case "erased":
      return "erased";
    default:
      return content;
  }
}

/** Which end of the index is on top. Last activity is the only column worth ordering by: every
 *  other one is an identifier. */
export type SortDirection = "newest" | "oldest";

/**
 * The page as drawn. Only the order is decided here: the launcher already applied every filter
 * over the whole record, so a second pass in the browser could only remove rows it deliberately
 * sent — and would put the two sides' answers at odds.
 *
 * `oldest` reverses the page rather than re-sorting it, so the two directions cannot disagree
 * about ties. It reverses *this page*, which is the honest reading of "show me these, backwards".
 */
export function orderedPage(
  rows: readonly ConversationRow[],
  direction: SortDirection,
): ConversationRow[] {
  return direction === "newest" ? [...rows] : [...rows].reverse();
}

/**
 * Which project the index should open on: the one last looked at if the record still holds it,
 * else the first. Remembered across visits so a round trip into a conversation and back does not
 * cost the operator their place.
 */
export function initialProject(
  projects: readonly ProjectRow[],
  remembered: string,
): string {
  if (remembered && projects.some((project) => project.name === remembered))
    return remembered;
  return projects[0]?.name ?? "";
}

/**
 * Who owns a conversation, as an operator would recognise them.
 *
 * An account id is opaque on purpose (ADR 0071) and unreadable by design: `acct_2113d6…` tells
 * nobody anything. The name is what the directory knows, the address is the fallback everybody has,
 * and the id is what is left when the launcher was not allowed to ask or the directory holds no row
 * — which is honest, not a placeholder: it is the only true thing known about that owner.
 */
export function ownerLabel(row: {
  user_id: string | null;
  user_name?: string | null;
  user_email?: string | null;
}): string {
  return row.user_name?.trim() || row.user_email?.trim() || row.user_id || "—";
}

/** The second line under the name: the address, where it is not already the label. */
export function ownerHint(row: {
  user_id: string | null;
  user_name?: string | null;
  user_email?: string | null;
}): string {
  const label = ownerLabel(row);
  const email = row.user_email?.trim() ?? "";
  return email && email !== label ? email : "";
}
