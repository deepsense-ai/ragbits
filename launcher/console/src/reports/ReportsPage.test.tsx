import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ReportsPage } from "./ReportsPage";
import { EMPTY_RANGE } from "../console/timeRange";
import {
  type ReportRow,
  ALL_KINDS,
  noLinkReason,
  reportExcerptId,
  reportLinkLabel,
  reportOpensConversation,
  reportsEndpoint,
  toggleKind,
} from "./reportsState";

function report(over: Partial<ReportRow> = {}): ReportRow {
  return {
    source: "report",
    id: "1",
    category: null,
    message_id: null,
    tenant_id: "acme.example",
    kind: "bug",
    status: "new",
    description: "the answer cited a policy that does not exist",
    user_id: "ada",
    conversation_id: "c1",
    include_conversation: true,
    diagnostics: null,
    created_at: "2026-08-24T09:00:00Z",
    updated_at: "2026-08-24T09:00:00Z",
    project: "billing",
    ...over,
  };
}

/** The launcher's answer: one page, and the size of the set it is a page of. */
function listing(reports: ReportRow[], over: Record<string, unknown> = {}) {
  return {
    reports,
    total: reports.length,
    offset: 0,
    limit: 50,
    notices: [],
    installed: true,
    ...over,
  };
}

/** A fetch stub that records the URLs the page asked for. */
function serving(payload: unknown) {
  const calls: string[] = [];
  const fetcher = vi.fn((url: string) => {
    calls.push(url);
    return Promise.resolve({
      ok: true,
      json: async () => payload,
      text: async () => "",
    });
  });
  return { fetcher, calls };
}

afterEach(() => {
  // Unmount before the environment goes: a page with a fetch in flight would otherwise settle
  // into a torn-down DOM.
  cleanup();
  vi.unstubAllGlobals();
});

describe("what the page asks the launcher for", () => {
  const parse = (url: string) => new URL(url, "https://x").searchParams;

  /** Every chip on is the absence of a filter, not a match on the four: the record can hold a kind
   *  this console has no chip for, and a filter nobody set must not drop it. */
  it("names no kinds while every chip is on", () => {
    expect(parse(reportsEndpoint(ALL_KINDS, EMPTY_RANGE, 0)).has("kinds")).toBe(
      false,
    );
  });

  it("names the selection once it is one", () => {
    const query = parse(
      reportsEndpoint(new Set(["bug", "thumbs-down"]), EMPTY_RANGE, 0),
    );

    expect(query.get("kinds")).toBe("bug,thumbs-down");
  });

  /** Nothing selected is a filter that matches nothing. Sending no `kinds` at all would read as
   *  "no filter" on the launcher and put back the rows the operator just switched off. */
  it("sends an empty selection rather than none", () => {
    const query = parse(reportsEndpoint(new Set(), EMPTY_RANGE, 0));

    expect(query.get("kinds")).toBe("");
  });

  it("carries the window and the page", () => {
    const query = parse(
      reportsEndpoint(
        ALL_KINDS,
        { from: "2026-08-20", to: "2026-08-24", fromHour: "09:00", toHour: "" },
        50,
      ),
    );

    expect(query.get("from")).toBe("2026-08-20");
    expect(query.get("to")).toBe("2026-08-24");
    expect(query.get("from_hour")).toBe("09:00");
    expect(query.has("to_hour")).toBe(false);
    expect(query.get("offset")).toBe("50");
    expect(query.get("limit")).toBe("50");
  });

  it("toggles one chip without touching the others", () => {
    const off = toggleKind(ALL_KINDS, "bug");

    expect(off.has("bug")).toBe(false);
    expect(off.size).toBe(ALL_KINDS.size - 1);
    expect(toggleKind(off, "bug")).toEqual(new Set(ALL_KINDS));
  });
});

describe("whether a report opens its conversation", () => {
  it("opens one the filer asked the team to read", () => {
    expect(reportOpensConversation(report())).toBe(true);
  });

  /** The checkbox is what the filer was asked, so a report they declined to share offers no
   *  link — whatever the operator's role would otherwise permit. */
  it("offers nothing where the filer declined", () => {
    expect(
      reportOpensConversation(report({ include_conversation: false })),
    ).toBe(false);
  });

  /** A selection is consent to part of the conversation: the link opens the whole of it, so the
   *  row says how many messages were shared instead of offering it. */
  it("offers no link to a conversation the filer shared only in part", () => {
    const partial = report({ selected_message_count: 3 });

    expect(reportOpensConversation(partial)).toBe(false);
    expect(noLinkReason(partial)).toBe("3 messages selected");
    expect(noLinkReason(report({ selected_message_count: 1 }))).toBe(
      "1 message selected",
    );
  });

  it("opens the excerpt of a selection instead, until the filer takes it back", () => {
    const shared = report({ selected_message_count: 2, excerpt_conversation_id: "x1" });

    expect(reportExcerptId(shared)).toBe("x1");
    expect(reportExcerptId({ ...shared, excerpt_conversation_id: null })).toBeNull();
    expect(reportExcerptId(report({ selected_message_count: 2 }))).toBeNull();
  });

  it("still opens the excerpt after the source was erased and its selection scrubbed", () => {
    // Erasing the source clears the selection and the consent; the excerpt outlives it (ADR 0185).
    const scrubbed = report({
      conversation_id: null,
      include_conversation: false,
      selected_message_count: 0,
      excerpt_conversation_id: "x1",
    });

    expect(reportOpensConversation(scrubbed)).toBe(false);
    expect(reportExcerptId(scrubbed)).toBe("x1");
  });

  it("says what its link opens: the conversation, the shared messages, or the excerpt left", () => {
    const shared = { excerpt_conversation_id: "x1" };

    expect(reportLinkLabel(report())).toBe("open the conversation →");
    expect(reportLinkLabel(report({ ...shared, selected_message_count: 2 }))).toBe(
      "open the 2 shared messages →",
    );
    expect(reportLinkLabel(report({ ...shared, selected_message_count: 1 }))).toBe(
      "open the 1 shared message →",
    );
    expect(
      reportLinkLabel(
        report({ ...shared, conversation_id: null, include_conversation: false }),
      ),
    ).toBe("open the shared excerpt →");
  });

  it("treats a row from a project that sends no count as a whole share", () => {
    expect(reportOpensConversation(report({ selected_message_count: 0 }))).toBe(
      true,
    );
    expect(reportOpensConversation(report())).toBe(true);
  });

  /** An erasure nulls the id and forces the flag false, so a scrubbed report links nowhere. */
  it("offers nothing once the conversation is erased away", () => {
    expect(
      reportOpensConversation(
        report({ conversation_id: null, include_conversation: false }),
      ),
    ).toBe(false);
  });

  /** Rating a message never puts the consent question to anybody, so a thumb carries no answer
   *  — and the console does not supply one. Only an explicit yes opens a conversation. */
  it("offers nothing for a rating, which nobody was asked about", () => {
    const rating = report({
      source: "rating",
      kind: "thumbs-down",
      include_conversation: null,
    });

    expect(reportOpensConversation(rating)).toBe(false);
    expect(noLinkReason(rating)).toBe("not offered for review");
  });

  /** The three reasons read differently on purpose: a refusal is not the same as a question
   *  never put, and neither is the same as having no conversation to link. */
  it("says which of the three reasons applies", () => {
    expect(noLinkReason(report({ include_conversation: false }))).toBe(
      "not shared by the filer",
    );
    expect(noLinkReason(report({ conversation_id: null }))).toBe(
      "filed without one",
    );
  });
});

describe("the page", () => {
  it("offers the link to a whole share and the count to a partial one", async () => {
    const { fetcher } = serving(
      listing([
        { ...report(), description: "whole share" },
        {
          ...report({ id: "2", selected_message_count: 2 }),
          description: "partial share",
        },
      ]),
    );
    vi.stubGlobal("fetch", fetcher);

    render(<ReportsPage openConversation={() => {}} mayReadConversation={() => true} />);
    fireEvent.click(await screen.findByRole("button", { name: "whole share" }));
    expect(screen.getByText("open the conversation →")).toBeInTheDocument();
    cleanup();

    render(<ReportsPage openConversation={() => {}} mayReadConversation={() => true} />);
    fireEvent.click(
      await screen.findByRole("button", { name: "partial share" }),
    );
    expect(screen.queryByText("open the conversation →")).toBeNull();
    expect(screen.getByText("2 messages selected")).toBeInTheDocument();
  });

  it("offers no link to the conversation without access to read it", async () => {
    const { fetcher } = serving(
      listing([{ ...report(), description: "whole share" }]),
    );
    vi.stubGlobal("fetch", fetcher);

    render(<ReportsPage openConversation={() => {}} mayReadConversation={() => false} />);
    fireEvent.click(await screen.findByRole("button", { name: "whole share" }));
    expect(screen.queryByText("open the conversation →")).toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("lists the page the launcher answered with", async () => {
    const { fetcher } = serving(
      listing([
        { ...report(), description: "it crashed on send" },
        {
          ...report({ id: "2", kind: "feedback" }),
          description: "love the citations",
        },
      ]),
    );
    vi.stubGlobal("fetch", fetcher);

    render(<ReportsPage openConversation={() => {}} mayReadConversation={() => true} />);

    expect(await screen.findByText("it crashed on send")).toBeInTheDocument();
    expect(screen.getByText("love the citations")).toBeInTheDocument();
  });

  /** The chips are a selection over the whole record, so they are a new request rather than a
   *  narrowing of the answer already on screen — which could only hide rows that were sent. */
  it("asks again when a chip is switched off, and when all brings it back", async () => {
    const { fetcher, calls } = serving(listing([report()]));
    vi.stubGlobal("fetch", fetcher);

    render(<ReportsPage openConversation={() => {}} mayReadConversation={() => true} />);
    await screen.findByText(/cited a policy/);
    expect(new URL(calls[0], "https://x").searchParams.has("kinds")).toBe(
      false,
    );

    fireEvent.click(screen.getByRole("button", { name: "feedback" }));
    await waitFor(() => expect(calls).toHaveLength(2));
    expect(new URL(calls[1], "https://x").searchParams.get("kinds")).toBe(
      "bug,thumbs-up,thumbs-down",
    );

    fireEvent.click(screen.getByRole("button", { name: "all" }));
    await waitFor(() => expect(calls).toHaveLength(3));
    expect(new URL(calls[2], "https://x").searchParams.has("kinds")).toBe(
      false,
    );
  });

  /** A page is a window on a bigger set, and the footer says which window: without it an operator
   *  on the second page cannot tell whether there is a third. */
  it("pages through the set and says where it is", async () => {
    const rows = Array.from({ length: 50 }, (_, index) =>
      report({ id: String(index), description: `report ${index}` }),
    );
    const { fetcher, calls } = serving(listing(rows, { total: 120 }));
    vi.stubGlobal("fetch", fetcher);

    render(<ReportsPage openConversation={() => {}} mayReadConversation={() => true} />);
    await screen.findByText("report 0");
    expect(screen.getByText("1–50 of 120")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "← newer" })).toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: "older →" }));
    await waitFor(() => expect(calls).toHaveLength(2));
    expect(new URL(calls[1], "https://x").searchParams.get("offset")).toBe(
      "50",
    );
  });

  /** A narrower filter can leave fewer rows than the page the operator is on, which would answer
   *  an empty page rather than the rows they were looking for. */
  it("returns to the first page when the filter changes", async () => {
    const { fetcher, calls } = serving(
      listing([report()], { total: 120, offset: 50 }),
    );
    vi.stubGlobal("fetch", fetcher);

    render(<ReportsPage openConversation={() => {}} mayReadConversation={() => true} />);
    await screen.findByText(/cited a policy/);
    fireEvent.click(screen.getByRole("button", { name: "older →" }));
    await waitFor(() => expect(calls).toHaveLength(2));

    fireEvent.click(screen.getByRole("button", { name: "bug" }));
    await waitFor(() => expect(calls).toHaveLength(3));
    expect(new URL(calls[2], "https://x").searchParams.get("offset")).toBe("0");
  });

  /** A project that could not be read is neither dropped nor allowed to take the page down: the
   *  operator gets the rows that arrived and a line naming what did not. */
  it("shows a project’s notice beside the rows that arrived", async () => {
    const { fetcher } = serving(
      listing([report()], { notices: ["support: reports read failed"] }),
    );
    vi.stubGlobal("fetch", fetcher);

    render(<ReportsPage openConversation={() => {}} mayReadConversation={() => true} />);

    expect(
      await screen.findByText("support: reports read failed"),
    ).toBeInTheDocument();
    expect(screen.getByText(/cited a policy/)).toBeInTheDocument();
  });

  /** "Nobody has filed anything" is a claim about users; "nothing here could receive a report" is
   *  a claim about the deployment. */
  it("separates no reports from no reporting extension", async () => {
    const { fetcher } = serving(listing([], { installed: false }));
    vi.stubGlobal("fetch", fetcher);

    render(<ReportsPage openConversation={() => {}} mayReadConversation={() => true} />);

    expect(
      await screen.findByText(/no project here has the reporting extensions/i),
    ).toBeInTheDocument();
  });

  /** The launcher writes its refusals for an operator; the page shows them rather than an empty
   *  table, which would say nobody filed anything. */
  it("shows the launcher’s refusal", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve({
          ok: false,
          json: async () => ({}),
          text: async () =>
            "shop: the project’s host is not answering",
        }),
      ),
    );

    render(<ReportsPage openConversation={() => {}} mayReadConversation={() => true} />);

    expect(await screen.findByText(/host is not answering/)).toBeInTheDocument();
  });
});

describe("moving a report through triage", () => {
  /** A fetch stub that serves the listing and records what the triage write was sent. */
  function serveWithTriage(payload: unknown, answer?: { ok: boolean; body: unknown }) {
    const writes: { url: string; body: unknown }[] = [];
    const fetcher = vi.fn((url: string, init?: RequestInit) => {
      if ((init?.method ?? "GET") === "PUT") {
        writes.push({ url, body: JSON.parse(String(init?.body ?? "{}")) });
        const settled = answer ?? {
          ok: true,
          body: {
            status: "accepted",
            note: "on it",
            updated_at: "2026-09-01T09:00:00Z",
            updated_by: "ada@corp",
          },
        };
        return Promise.resolve({
          ok: settled.ok,
          json: async () => settled.body,
          text: async () => JSON.stringify(settled.body),
        });
      }
      return Promise.resolve({ ok: true, json: async () => payload, text: async () => "" });
    });
    return { fetcher, writes };
  }

  const openTheRow = async () =>
    fireEvent.click(await screen.findByRole("button", { name: /policy that does not exist/ }));

  it("sends all three parts of a report's address, since an id names one only within a tenant", async () => {
    const { fetcher, writes } = serveWithTriage(listing([report()]));
    vi.stubGlobal("fetch", fetcher);
    render(<ReportsPage openConversation={() => {}} mayReadConversation={() => true} />);
    await openTheRow();

    fireEvent.change(screen.getByRole("textbox", { name: /note/i }), {
      target: { value: "on it" },
    });
    fireEvent.click(screen.getByRole("button", { name: "accepted" }));

    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].url).toBe("/ragbits/api/console/reports/triage");
    expect(writes[0].body).toEqual({
      project: "billing",
      tenant_id: "acme.example",
      report_id: "1",
      status: "accepted",
      note: "on it",
    });
  });

  it("shows the launcher's answer without refetching the whole merged page", async () => {
    const { fetcher, writes } = serveWithTriage(listing([report()]));
    vi.stubGlobal("fetch", fetcher);
    render(<ReportsPage openConversation={() => {}} mayReadConversation={() => true} />);
    await openTheRow();
    fireEvent.click(screen.getByRole("button", { name: "accepted" }));

    await waitFor(() => expect(writes).toHaveLength(1));
    // The row now says where it got to and who moved it there, and nobody paid for a second scan.
    expect(await screen.findByText(/Moved to/)).toHaveTextContent("Moved to accepted by ada@corp");
    expect(fetcher.mock.calls.filter(([, init]) => (init as RequestInit)?.method === undefined)).toHaveLength(1);
  });

  it("says a refused move was refused, and leaves the row where it was", async () => {
    const { fetcher } = serveWithTriage(listing([report()]), {
      ok: false,
      body: { detail: 'status "wontfix" is not one of: new, accepted, in-progress, done, declined' },
    });
    vi.stubGlobal("fetch", fetcher);
    render(<ReportsPage openConversation={() => {}} mayReadConversation={() => true} />);
    await openTheRow();
    fireEvent.click(screen.getByRole("button", { name: "done" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/is not one of/);
  });

  /** A thumb is a signal about an answer, not a piece of work anyone accepts or declines
   *  (ADR 0016), so a rating is offered no lifecycle rather than one nobody can advance. */
  it("offers no triage for a rating", async () => {
    const { fetcher } = serveWithTriage(
      listing([report({ source: "rating", kind: "thumbs-down", status: null, id: "c1/m1" })]),
    );
    vi.stubGlobal("fetch", fetcher);
    render(<ReportsPage openConversation={() => {}} mayReadConversation={() => true} />);
    await openTheRow();

    expect(screen.queryByRole("group", { name: "Triage status" })).toBeNull();
  });
});
