/**
 * Reports: what users said went wrong, and what they liked, across every project.
 *
 * `rb2-bugreports` has shipped a `status` triage lifecycle and no screen to drive it since it was
 * written; this is the screen. It reads and does not write — moving a report to `triaged` means
 * writing to the agent that owns it, and the launcher's copy is a copy, not the source of truth.
 *
 * The launcher answers with one page of every project's reports at once, so the filters and the
 * paging are its business: narrowing a page after it arrives could only hide rows that were
 * already sent.
 *
 * A report links to its conversation only where the filer ticked "let the team read this". That
 * checkbox is what they were asked, so the console honours it as an answer, even though what
 * actually authorizes the read is the operator's own role.
 */
import { useEffect, useState } from "react";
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
  reportOpensConversation,
  reportsEndpoint,
  toggleKind,
} from "./reportsState";
import "./reports.css";

type Load =
  | { kind: "loading" }
  | { kind: "failed"; message: string }
  | { kind: "ok"; value: ReportsListing };

export function ReportsPage({
  openConversation,
}: {
  openConversation: (
    e: React.MouseEvent | undefined,
    target: ConversationTarget,
  ) => void;
}) {
  const [kinds, setKinds] = useState<ReadonlySet<ReportKind>>(ALL_KINDS);
  const [range, setRange] = useState<TimeRange>(EMPTY_RANGE);
  const [offset, setOffset] = useState(0);
  const [open, setOpen] = useState("");
  const [load, setLoad] = useState<Load>({ kind: "loading" });

  // One read of the whole record: the launcher merges every project it holds — not every project
  // the launcher still runs, which is what made a deleted project's reports vanish along with its
  // registration — then filters and pages what it merged.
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
        if (!cancelled) setLoad({ kind: "ok", value });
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
          <p className="eyebrow">AGENT CONSOLE / REPORTS</p>
          <h1>Reports</h1>
          <p>
            What people said about your agents: bug reports, feedback and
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
                  openConversation={openConversation}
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
  if (!reportOpensConversation(report) || !report.conversation_id) return null;
  return {
    agent: report.project,
    tenantId: report.tenant_id,
    conversationId: report.conversation_id,
  };
}

function ReportLine({
  report,
  expanded,
  onToggle,
  openConversation,
}: {
  report: ReportRow;
  expanded: boolean;
  onToggle: () => void;
  openConversation: (
    e: React.MouseEvent | undefined,
    target: ConversationTarget,
  ) => void;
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
        <td>{report.project}</td>
        <td>
          <button type="button" className="reportSummary" onClick={onToggle}>
            {report.description ?? "(no description)"}
          </button>
        </td>
      </tr>
      {expanded && (
        <tr className="reportDetail">
          <td colSpan={4}>
            <p className="reportText">{report.description}</p>
            <div className="reportFacts">
              <span>
                <small>FILER</small>
                <b>{report.user_id ?? "unattributed"}</b>
              </span>
              <span>
                <small>TENANT</small>
                <b>{report.tenant_id}</b>
              </span>
              {runId(report.diagnostics) && (
                <span>
                  <small>RUN</small>
                  <b className="mono">{runId(report.diagnostics)}</b>
                </span>
              )}
              <span>
                <small>CONVERSATION</small>
                <b>
                  {target ? (
                    <a
                      href={conversationHref(target)}
                      onClick={(e) => openConversation(e, target)}
                    >
                      open the conversation →
                    </a>
                  ) : (
                    noLinkReason(report)
                  )}
                </b>
              </span>
            </div>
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
