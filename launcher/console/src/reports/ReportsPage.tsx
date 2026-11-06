/**
 * Reports: what users said went wrong, and what they liked, across every project.
 *
 * `rb2-bugreports` has shipped a `status` triage lifecycle and nothing has ever moved it; this is
 * the screen that does. Where a report *got to* is the launcher's own record beside the project's
 * copy of the report (ADR 0146): the report is the project's, the decision is the operator's, and a
 * report about a stopped project is still triageable — which is the one that most needs answering.
 *
 * The launcher answers with one page of every project's reports at once, so the filters and the
 * paging are its business: narrowing a page after it arrives could only hide rows that were
 * already sent.
 *
 * A report links to its conversation only where the filer ticked "let the team read this". That
 * checkbox is what they were asked, so the console honours it as an answer, even though what
 * actually authorizes the read is the operator's own role.
 */
import { useCallback, useEffect, useState } from "react";
import { pageSummary, timeAgo } from "../console/format";
import { RangePicker } from "../console/RangePicker";
import { EMPTY_RANGE, type TimeRange } from "../console/timeRange";
import type { ConversationTarget } from "../conversation/conversationState";
import { conversationHref } from "../conversation/conversationState";
import {
  ALL_KINDS,
  KIND_FILTERS,
  PAGE_SIZE,
  type ReportKind,
  type ReportRow,
  type ReportsListing,
  noLinkReason,
  reportExcerptId,
  reportLinkLabel,
  reportOpensConversation,
  reportsEndpoint,
  STATUSES,
  type Status,
  TRIAGE_ROUTE,
  type Triage,
  statusLabel,
  triageBody,
  toggleKind,
} from "./reportsState";
import "./reports.css";

type Load =
  | { kind: "loading" }
  | { kind: "failed"; message: string }
  | { kind: "ok"; value: ReportsListing };

export function ReportsPage({
  openConversation,
  mayReadConversation,
}: {
  openConversation: (
    e: React.MouseEvent | undefined,
    target: ConversationTarget,
  ) => void;
  /** Whether the operator may read this project's conversations — reading reports is not that. */
  mayReadConversation: (project: string) => boolean;
}) {
  const [kinds, setKinds] = useState<ReadonlySet<ReportKind>>(ALL_KINDS);
  const [range, setRange] = useState<TimeRange>(EMPTY_RANGE);
  const [offset, setOffset] = useState(0);
  const [open, setOpen] = useState("");
  const [load, setLoad] = useState<Load>({ kind: "loading" });

  // One read of the whole record: the launcher merges every project it holds — not every project
  // the launcher still runs, which is what made a deleted project's reports vanish along with its
  // registration — then filters and pages what it merged.
  /** Triage the operator has just written, over the page they are looking at. The listing is a
   *  merge of every project's scan, so refetching to see one word change would cost that scan and
   *  lose their place; this holds the launcher's answer until the next load carries it anyway. */
  const [moved, setMoved] = useState<Record<string, Triage>>({});
  const [failedMove, setFailedMove] = useState("");

  const triage = useCallback(
    async (report: ReportRow, status: Status, note: string) => {
      setFailedMove("");
      try {
        const response = await fetch(TRIAGE_ROUTE, {
          method: "PUT",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(triageBody(report, status, note)),
        });
        const body = await response.text();
        if (!response.ok) {
          // The launcher refuses in JSON for what it can explain and plain text for the rest;
          // both end up as the one line above the table.
          let detail = body.trim();
          try {
            detail = (JSON.parse(body) as { detail?: string }).detail ?? detail;
          } catch {
            // Plain text already.
          }
          throw new Error(detail || `${response.status}`);
        }
        setMoved((old) => ({ ...old, [rowKey(report)]: JSON.parse(body) as Triage }));
      } catch (error) {
        setFailedMove((error as Error).message);
      }
    },
    [],
  );

  const url = reportsEndpoint(kinds, range, offset);
  useEffect(() => {
    let cancelled = false;
    setLoad({ kind: "loading" });
    void (async () => {
      try {
        const response = await fetch(url);
        if (!response.ok)
          throw new Error(
            (await response.text()).trim() || `${response.status}`,
          );
        const value = (await response.json()) as ReportsListing;
        if (cancelled) return;
        setLoad({ kind: "ok", value });
        // The launcher's answer now carries whatever was written, so the overlay has served its
        // purpose. Kept any longer it would outlive an edit made in another tab.
        setMoved({});
      } catch (error) {
        if (!cancelled)
          setLoad({ kind: "failed", message: (error as Error).message });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [url]);

  // A filter narrows the set, so the page the operator was on may not exist in it any more.
  const narrow = (change: () => void) => {
    setOffset(0);
    change();
  };

  const listing = load.kind === "ok" ? load.value : null;
  const rows = listing?.reports ?? [];
  const total = listing?.total ?? 0;
  return (
    <main>
      <header>
        <div>
          <p className="eyebrow">Project · Reports</p>
          <h1>Reports</h1>
          <p>
            What people said about this project: bug reports, feedback and
            ratings.
          </p>
        </div>
      </header>

      <section className="panel">
        <div className="panelHead">
          <div>
            <h2>Filed by users</h2>
            <p>Newest first. Click a row to read it in full.</p>
          </div>
        </div>
        <div className="filterBar">
          <div className="reportKinds" role="group" aria-label="Filter by kind">
            <button
              type="button"
              aria-pressed={kinds.size >= ALL_KINDS.size}
              onClick={() => narrow(() => setKinds(ALL_KINDS))}
            >
              all
            </button>
            {KIND_FILTERS.map((option) => (
              <button
                key={option.value}
                type="button"
                aria-pressed={kinds.has(option.value)}
                onClick={() =>
                  narrow(() => setKinds(toggleKind(kinds, option.value)))
                }
              >
                {option.label}
              </button>
            ))}
          </div>
          <RangePicker
            range={range}
            onChange={(next) => narrow(() => setRange(next))}
            label="Filed"
          />
        </div>

        {load.kind === "failed" && (
          <p className="reportNotice">{load.message}</p>
        )}
        {/* A refused write, beside the listing's own notices: the rows on screen are still the
            answer to what the operator asked, and only the move failed. */}
        {failedMove && (
          <p className="reportNotice" role="alert">
            Could not move that report: {failedMove}
          </p>
        )}
        {listing?.notices.map((notice) => (
          <p className="reportNotice" key={notice}>
            {notice}
          </p>
        ))}

        {load.kind === "loading" ? (
          <div className="empty">loading…</div>
        ) : !rows.length ? (
          <div className="empty">
            <b>Nothing filed</b>
            <p>
              {!kinds.size
                ? "No kind is selected. Pick one, or press all."
                : listing?.installed === false
                  ? "No project here has the reporting extensions installed."
                  : "Nothing matches the current filters."}
            </p>
          </div>
        ) : (
          <table className="reportTable">
            <thead>
              <tr>
                <th>Filed</th>
                <th>Kind</th>
                <th>Status</th>
                <th>Project</th>
                <th>What they said</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((report) => (
                <ReportLine
                  key={`${report.project} ${report.tenant_id} ${report.id}`}
                  report={report}
                  expanded={open === rowKey(report)}
                  onToggle={() =>
                    setOpen(open === rowKey(report) ? "" : rowKey(report))
                  }
                  openConversation={
                    mayReadConversation(report.project) ? openConversation : null
                  }
                  triage={moved[rowKey(report)] ?? report.triage ?? null}
                  onTriage={triage}
                />
              ))}
            </tbody>
          </table>
        )}

        {total > 0 && (
          <div className="pager">
            <span>{pageSummary(offset, rows.length, total)}</span>
            <button
              type="button"
              disabled={offset === 0}
              onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
            >
              ← newer
            </button>
            <button
              type="button"
              disabled={offset + rows.length >= total}
              onClick={() => setOffset(offset + PAGE_SIZE)}
            >
              older →
            </button>
          </div>
        )}
      </section>
    </main>
  );
}

const rowKey = (report: ReportRow) =>
  `${report.project} ${report.tenant_id} ${report.id}`;

/** The conversation a row opens, or `null` — returning the target rather than a boolean is what
 *  keeps the caller from having to assert that the id it just checked is really there. */
function conversationOf(report: ReportRow): ConversationTarget | null {
  const conversationId = reportOpensConversation(report)
    ? report.conversation_id
    : reportExcerptId(report);
  if (!conversationId) return null;
  return {
    agent: report.project,
    tenantId: report.tenant_id,
    conversationId,
  };
}

function ReportLine({
  report,
  expanded,
  onToggle,
  openConversation,
  triage,
  onTriage,
}: {
  report: ReportRow;
  expanded: boolean;
  onToggle: () => void;
  /** `null` when the operator may not read the conversation: the report is shown without its link. */
  openConversation:
    | ((e: React.MouseEvent | undefined, target: ConversationTarget) => void)
    | null;
  /** What an operator last wrote, if anyone has — the launcher's answer, or what it served. */
  triage: Triage | null;
  onTriage: (report: ReportRow, status: Status, note: string) => Promise<void>;
}) {
  const target = conversationOf(report);
  const filed = report.created_at
    ? timeAgo(report.created_at, new Date())
    : "unknown";
  return (
    <>
      <tr>
        <td title={report.created_at ?? ""}>{filed}</td>
        <td>
          <span className={`reportKind ${report.kind ?? ""}`}>
            {report.kind ?? "—"}
          </span>
        </td>
        <td>
          {report.source === "report" ? (
            <span className={`reportStatus ${triage?.status ?? report.status ?? "new"}`}>
              {statusLabel(triage?.status ?? report.status)}
            </span>
          ) : (
            // A thumb is a signal about an answer, not a piece of work anyone accepts or declines
            // (ADR 0016), so the column is empty for one rather than inventing a lifecycle.
            <span className="reportStatus isNone">—</span>
          )}
        </td>
        <td>{report.project}</td>
        <td>
          <button type="button" className="reportSummary" onClick={onToggle}>
            {report.description ?? "(no description)"}
          </button>
        </td>
      </tr>
      {expanded && (
        <tr className="reportDetail">
          <td colSpan={5}>
            <p className="reportText">{report.description}</p>
            <div className="reportFacts">
              <span>
                <small>Filer</small>
                <b>{report.user_id ?? "unattributed"}</b>
              </span>
              <span>
                <small>Tenant</small>
                <b>{report.tenant_id}</b>
              </span>
              {runId(report.diagnostics) && (
                <span>
                  <small>Run</small>
                  <b className="mono">{runId(report.diagnostics)}</b>
                </span>
              )}
              <span>
                <small>Conversation</small>
                <b>
                  {target && openConversation ? (
                    <a
                      href={conversationHref(target)}
                      onClick={(e) => openConversation(e, target)}
                    >
                      {reportLinkLabel(report)}
                    </a>
                  ) : target ? (
                    "needs conversation access"
                  ) : (
                    noLinkReason(report)
                  )}
                </b>
              </span>
            </div>
            {report.source === "report" && (
              <TriageControl report={report} triage={triage} onTriage={onTriage} />
            )}
            <Diagnostics diagnostics={report.diagnostics} />
          </td>
        </tr>
      )}
    </>
  );
}

/** The run the widget was on when the modal opened — the one field here that joins a report to a
 *  log line, so it is a fact beside the others rather than a line in a JSON blob. */
function runId(diagnostics: Record<string, unknown> | null): string {
  const value = diagnostics?.run_id;
  return typeof value === "string" ? value : "";
}

/**
 * The rest of what the client sent: the page URL, the browser and the viewport.
 *
 * Collapsed, because it answers a question an operator asks rarely and has to scroll past always.
 * Kept rather than dropped: a rendering bug is reported in words that mean nothing without knowing
 * which browser at which width, and the extension already limits this to an allowlisted shape with
 * the query string stripped, so nothing sensitive rides along.
 */
/**
 * Where this report got to, and the one control that moves it.
 *
 * A closed set of five, rendered as the queue is worked: three open states, then the two ways a
 * report leaves it. Free text would make "in progress", "in-progress" and "wip" three statuses and
 * the column unreadable exactly when the queue is long enough to matter.
 *
 * The note is optional and is sent with the status rather than on its own — one decision, one
 * write. Who moved it last is shown beside it, because a decision nobody is named for is one
 * nobody can ask about.
 */
function TriageControl({
  report,
  triage,
  onTriage,
}: {
  report: ReportRow;
  triage: Triage | null;
  onTriage: (report: ReportRow, status: Status, note: string) => Promise<void>;
}) {
  const [note, setNote] = useState(triage?.note ?? "");
  const [busy, setBusy] = useState("");
  const current = triage?.status ?? report.status ?? "new";
  const move = async (status: Status) => {
    setBusy(status);
    try {
      await onTriage(report, status, note);
    } finally {
      setBusy("");
    }
  };
  return (
    <div className="reportTriage">
      <div className="reportTriageStates" role="group" aria-label="Triage status">
        {STATUSES.map((option) => (
          <button
            key={option.value}
            type="button"
            className={option.value === current ? "isCurrent" : ""}
            aria-pressed={option.value === current}
            disabled={!!busy}
            onClick={() => void move(option.value)}
          >
            {busy === option.value ? "…" : option.label}
          </button>
        ))}
      </div>
      <label className="reportTriageNote">
        <span>Note</span>
        <input
          type="text"
          value={note}
          placeholder="Why it is where it is — for whoever reads this next"
          onChange={(event) => setNote(event.target.value)}
        />
      </label>
      {triage && (
        <p className="reportTriageWho">
          Moved to <b>{statusLabel(triage.status)}</b> by {triage.updated_by}
          {triage.updated_at ? ` ${timeAgo(triage.updated_at, new Date())}` : ""}.
        </p>
      )}
    </div>
  );
}

function Diagnostics({
  diagnostics,
}: {
  diagnostics: Record<string, unknown> | null;
}) {
  if (!diagnostics || !Object.keys(diagnostics).length) return null;
  return (
    <details className="reportDiagnostics">
      <summary>client details</summary>
      <pre>{JSON.stringify(diagnostics, null, 2)}</pre>
    </details>
  );
}
