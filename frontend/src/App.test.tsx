/** Component tests for the App shell (the ./api module is fully mocked). */

import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import type {
  NotificationsPage as NotificationsData,
  Opportunity,
  OpportunityDetail,
  OpportunityPage,
  SearchPage,
  Source,
} from "./types";

vi.mock("./api", () => ({
  ApiError: class ApiError extends Error {
    status: number;
    detail: string;
    constructor(status: number, detail: string) {
      super(`API error ${status}: ${detail}`);
      this.name = "ApiError";
      this.status = status;
      this.detail = detail;
    }
  },
  isAbortError: (error: unknown) =>
    error instanceof Error && error.name === "AbortError",
  listOpportunities: vi.fn(),
  listSources: vi.fn(),
  listCoverage: vi.fn(),
  getFacets: vi.fn(),
  getOpportunity: vi.fn(),
  getDuplicates: vi.fn(),
  getNotifications: vi.fn(),
  searchOpportunities: vi.fn(),
  documentFileUrl: (id: number) => `/api/documents/${id}/file`,
  startTenderFetch: vi.fn(),
  fetchTenderDocument: vi.fn(),
  finishTenderFetch: vi.fn(),
  startTenderAnalysis: vi.fn(),
  getTenderAnalysis: vi.fn(),
  askTenderQuestion: vi.fn(),
}));

import * as api from "./api";
const mockedList = vi.mocked(api.listOpportunities);
const mockedListSources = vi.mocked(api.listSources);
const mockedListCoverage = vi.mocked(api.listCoverage);
const mockedFacets = vi.mocked(api.getFacets);
const mockedSearch = vi.mocked(api.searchOpportunities);
const mockedGet = vi.mocked(api.getOpportunity);
const mockedGetDuplicates = vi.mocked(api.getDuplicates);
const mockedNotifications = vi.mocked(api.getNotifications);
const mockedGetTenderAnalysis = vi.mocked(api.getTenderAnalysis);
const mockedStartFetch = vi.mocked(api.startTenderFetch);
const mockedFetchDocument = vi.mocked(api.fetchTenderDocument);
const mockedFinishFetch = vi.mocked(api.finishTenderFetch);
const mockedAsk = vi.mocked(api.askTenderQuestion);

// RTL cannot auto-register cleanup when vitest globals are off.
afterEach(() => {
  cleanup();
});

function makeOpportunity(overrides: Partial<Opportunity> = {}): Opportunity {
  return {
    id: 1,
    source_id: 1,
    external_id: "TS0000015263E",
    reference_number: "P89833",
    title: "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    organization: "Ministry of National Health Services",
    description: null,
    source_url:
      "https://epms.ppra.gov.pk/public/tenders/tender-details/TS0000015263E",
    published_at: "2026-09-30T11:00:00+05:00",
    deadline: "2026-10-21T11:00:00+05:00",
    location: "Islamabad",
    province: null,
    category: null,
    sector: null,
    department: null,
    procurement_type: null,
    content_hash: "abc123",
    first_seen_at: "2026-10-01T00:00:00+00:00",
    last_seen_at: "2026-10-01T00:00:00+00:00",
    last_verified_at: "2026-10-01T00:00:00+00:00",
    ...overrides,
  };
}

const page: OpportunityPage = {
  total: 2,
  limit: 20,
  offset: 0,
  opportunities: [
    makeOpportunity(),
    makeOpportunity({
      id: 2,
      external_id: "TS0000015253E",
      reference_number: null,
      title: "Supply of laboratory equipment for district hospital",
    }),
  ],
};

const sources: Source[] = [
  {
    id: 1,
    name: "PPRA EPMS",
    adapter_type: "PPRAEpmsAdapter",
    source_kind: "government",
    active: 1,
    robots_allowed: 1,
    terms_checked: 1,
    requires_authentication: 0,
    crawl_frequency: null,
    last_crawled_at: null,
    last_success_at: null,
    base_url: "https://epms.ppra.gov.pk",
    last_status: "ok",
    consecutive_failures: 0,
    opportunity_count: 2,
    last_error: null,
  },
];

const searchPage: SearchPage = {
  query: "medical",
  total: 1,
  limit: 20,
  offset: 0,
  results: [
    {
      opportunity_id: 1,
      external_id: "TS0000015263E",
      source_id: 1,
      title: "Re-tender for Maintenance Store Items SZHL FY 2026-27",
      organization: "Ministry of National Health Services",
      snippet: "supply of medical equipment and furniture",
      deadline: "2026-10-21T11:00:00+05:00",
      location: null,
      category: null,
      procurement_type: null,
      reference_number: null,
      source_url:
        "https://epms.ppra.gov.pk/public/tenders/tender-details/TS0000015263E",
      rank: -3.2,
    },
  ],
};

const detail: OpportunityDetail = {
  ...makeOpportunity({ id: 2, title: "Supply of laboratory equipment for district hospital" }),
  documents: [
    { id: 1, url: "https://epms.ppra.gov.pk/pdf?file=tender.pdf", filename: "tender.pdf" },
  ],
  updates: [],
};

const notifications: NotificationsData = {
  generated_at: "2026-10-06T12:00:00+00:00",
  window_days: 7,
  new_tenders: [makeOpportunity()],
  new_total: 1,
  closing_soon: [
    makeOpportunity({ id: 3, title: "Installation of solar panels at district court" }),
  ],
  closing_total: 1,
};


const defaultBrowseParams = {
  limit: 20,
  offset: 0,
  sourceKinds: ["government", "corporate"],
  sourceIds: undefined,
  location: undefined,
  category: undefined,
  sector: undefined,
  department: undefined,
  procurementType: undefined,
  sort: "closing" as const,
  includeDuplicates: undefined,
};

beforeEach(() => {
  window.location.hash = "";
  vi.resetAllMocks();
  mockedList.mockResolvedValue(page);
  localStorage.clear();
  mockedListSources.mockResolvedValue(sources);
  mockedListCoverage.mockResolvedValue([]);
  mockedFacets.mockResolvedValue({
    provinces: ["Punjab", "Sindh"],
    locations: ["Karachi", "Lahore"],
    categories: [],
    sectors: [],
    departments: [],
    procurement_types: ["goods", "works", "services"],
    source_ids: [1],
  });
  mockedSearch.mockResolvedValue(searchPage);
  mockedGetDuplicates.mockResolvedValue([]);
  mockedNotifications.mockResolvedValue(notifications);
  mockedGetTenderAnalysis.mockResolvedValue({
    opportunity_id: 2,
    status: "not_started",
    stage: null,
    error: null,
    summary: null,
    fields: {},
    notes: [],
    documents: [],
  });
  mockedStartFetch.mockResolvedValue({
    run_id: "run-1",
    cached: false,
    candidates: [
      { index: 0, url: "https://epms.ppra.gov.pk/pdf?file=tender.pdf", label: "tender.pdf" },
    ],
    details: [
      {
        label: "Bid Security",
        value: "PKR 100,000",
        source_url: "https://epms.ppra.gov.pk/public/tenders/tender-details/TS0000015263E",
        fetched_at: "2026-12-18T10:00:00+00:00",
      },
    ],
    documents: [],
    last_fetched_at: null,
    access_status: null,
    access_reason: null,
  });
  mockedFetchDocument.mockResolvedValue({
    run_id: "run-1",
    candidate_index: 0,
    status: "ok",
    status_label: "ok",
    status_reason: null,
    mime_type: "application/pdf",
    byte_size: 2048,
    content_hash: "abcdef1234567890",
    page_count: 3,
    extraction_method: "text",
    extraction_status: "ok",
    warnings: [],
    duplicate_of: null,
    document_id: 1,
    total_candidates: 1,
  });
  mockedFinishFetch.mockResolvedValue({
    run_id: "run-1",
    status: "ready",
    details: [
      {
        label: "Bid Security",
        value: "PKR 100,000",
        source_url: "https://epms.ppra.gov.pk/public/tenders/tender-details/TS0000015263E",
        fetched_at: "2026-12-18T10:00:00+00:00",
      },
    ],
    documents: [
      {
        id: 1,
        url: "https://epms.ppra.gov.pk/pdf?file=tender.pdf",
        filename: "tender.pdf",
        mime_type: "application/pdf",
        byte_size: 2048,
        content_hash: "abcdef1234567890",
        page_count: 3,
        extraction_method: "text",
        extraction_status: "ok",
        access_status: "ok",
        stored: true,
        warnings: ["Page 2 had no text"],
      },
    ],
    last_fetched_at: "2026-12-18T10:00:00+00:00",
    access_status: null,
    access_reason: null,
  });
  mockedAsk.mockResolvedValue({
    answer: "The bid security is PKR 100,000.",
    citations: [
      {
        document: "tender.pdf",
        page: 1,
        source_url: "https://epms.ppra.gov.pk/pdf?file=tender.pdf",
        document_id: 1,
        quote: "Bid Security: PKR 100,000",
        verified: true,
      },
    ],
    retrieved: [],
  });
});

describe("App browse mode", () => {
  it("renders the opportunity list with paging metadata", async () => {
    render(<App />);
    expect(
      await screen.findByText(
        "Re-tender for Maintenance Store Items SZHL FY 2026-27",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Supply of laboratory equipment for district hospital"),
    ).toBeInTheDocument();
    expect(screen.getByText("Showing 1–2 of 2")).toBeInTheDocument();
    expect(mockedList).toHaveBeenCalledWith(
      defaultBrowseParams,
      expect.anything(),
    );
  });

  it("credits every registered source in the footer", async () => {
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    expect(
      screen.getByText(/Data from public PPRA EPMS pages\./),
    ).toBeInTheDocument();
  });

  it("filters by city through the searchable dropdown", async () => {
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    const city = screen.getByLabelText("Filter by city");
    fireEvent.focus(city);
    fireEvent.change(city, { target: { value: "kar" } });
    fireEvent.click(
      await screen.findByRole("option", { name: "Karachi" }),
    );
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        { ...defaultBrowseParams, location: "Karachi" },
        expect.anything(),
      ),
    );
  });

  it("offers the industries, categories and departments the tenders carry", async () => {
    mockedFacets.mockResolvedValue({
      provinces: [],
      locations: [],
      categories: ["agriculture goods", "software consultancy"],
      sectors: ["agriculture & livestock", "it & telecom"],
      departments: ["agriculture", "information technology", "information & broadcasting"],
      procurement_types: [],
      source_ids: [1],
    });
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    expect(mockedList).toHaveBeenCalledWith(
      defaultBrowseParams,
      expect.anything(),
    );
    expect(
      await screen.findByRole("option", { name: "IT & Telecom" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "Agriculture & Livestock" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "software consultancy" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "agriculture goods" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "Information Technology" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "Agriculture" }),
    ).toBeInTheDocument();
    // Values no tender carries are not offered, even IT ones from the old
    // fixed vocabulary.
    expect(
      screen.queryByRole("option", { name: "Cyber Security" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: "Networking" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: "Defence Production" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByLabelText<HTMLSelectElement>("Filter by industry").value,
    ).toBe("");

    fireEvent.change(screen.getByLabelText("Filter by industry"), {
      target: { value: "it & telecom" },
    });
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        { ...defaultBrowseParams, sector: "it & telecom" },
        expect.anything(),
      ),
    );

    fireEvent.change(screen.getByLabelText("Filter by department"), {
      target: { value: "information technology" },
    });
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        {
          ...defaultBrowseParams,
          sector: "it & telecom",
          department: "information technology",
        },
        expect.anything(),
      ),
    );
  });

  it("offers an industry filter instead of an organization filter", async () => {
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    expect(screen.getByLabelText("Filter by industry")).toBeInTheDocument();
    expect(
      screen.queryByLabelText("Filter by organization"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByPlaceholderText("Contains…"),
    ).not.toBeInTheDocument();
  });

  it("filters by procurement type and sorts by closing soon", async () => {
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    fireEvent.change(screen.getByLabelText("Filter by procurement type"), {
      target: { value: "works" },
    });
    fireEvent.change(screen.getByLabelText("Order by"), {
      target: { value: "closing" },
    });
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        {
          ...defaultBrowseParams,
          procurementType: "works",
          sort: "closing",
        },
        expect.anything(),
      ),
    );
  });

  it("reveals duplicate listings when the mirror toggle is on", async () => {
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    fireEvent.click(screen.getByLabelText("Include duplicate listings"));
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        { ...defaultBrowseParams, includeDuplicates: true },
        expect.anything(),
      ),
    );
  });

  it("offers one Sources panel with kind checkboxes and multi-select", async () => {
    mockedListSources.mockResolvedValue([
      ...sources,
      {
        ...sources[0],
        id: 7,
        name: "PIA Tenders",
        adapter_type: "PiaAdapter",
        source_kind: "corporate",
      },
    ]);
    mockedFacets.mockResolvedValue({
      provinces: [],
      locations: [],
      categories: [],
      sectors: [],
      departments: [],
      procurement_types: [],
      source_ids: [1, 7],
    });
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );

    const trigger = screen.getByLabelText("Filter by sources");
    expect(trigger).toHaveTextContent("All sources");
    fireEvent.click(trigger);

    const panel = screen.getByRole("group", { name: "Source options" });
    expect(
      within(panel).getByRole("checkbox", { name: "Government" }),
    ).toBeChecked();
    expect(
      within(panel).getByRole("checkbox", { name: "Private" }),
    ).toBeChecked();
    expect(
      within(panel).getByRole("checkbox", { name: "PPRA EPMS" }),
    ).not.toBeChecked();

    fireEvent.click(
      within(panel).getByRole("checkbox", { name: "PIA Tenders" }),
    );
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        { ...defaultBrowseParams, sourceIds: [7] },
        expect.anything(),
      ),
    );
    expect(screen.getByLabelText("Filter by sources")).toHaveTextContent(
      "Sources (1)",
    );

    // Unchecking Private drops the corporate source from the selection.
    fireEvent.click(
      within(panel).getByRole("checkbox", { name: "Private" }),
    );
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        {
          ...defaultBrowseParams,
          sourceKinds: ["government"],
          sourceIds: undefined,
        },
        expect.anything(),
      ),
    );
    expect(screen.getByLabelText("Filter by sources")).toHaveTextContent(
      "All sources",
    );
  });

  it("searches the Sources list and shows an empty state", async () => {
    mockedListSources.mockResolvedValue([
      ...sources,
      {
        ...sources[0],
        id: 7,
        name: "PIA Tenders",
        adapter_type: "PiaAdapter",
        source_kind: "corporate",
      },
    ]);
    mockedFacets.mockResolvedValue({
      provinces: [],
      locations: [],
      categories: [],
      sectors: [],
      departments: [],
      procurement_types: [],
      source_ids: [1, 7],
    });
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    fireEvent.click(screen.getByLabelText("Filter by sources"));
    const panel = screen.getByRole("group", { name: "Source options" });

    fireEvent.change(within(panel).getByLabelText("Search sources"), {
      target: { value: "pia" },
    });
    expect(
      within(panel).getByRole("checkbox", { name: "PIA Tenders" }),
    ).toBeInTheDocument();
    expect(
      within(panel).queryByRole("checkbox", { name: "PPRA EPMS" }),
    ).not.toBeInTheDocument();

    fireEvent.change(within(panel).getByLabelText("Search sources"), {
      target: { value: "nothing" },
    });
    expect(within(panel).getByText("No sources found")).toBeInTheDocument();
  });

  it("selects all visible sources and clears them", async () => {
    mockedListSources.mockResolvedValue([
      ...sources,
      {
        ...sources[0],
        id: 7,
        name: "PIA Tenders",
        adapter_type: "PiaAdapter",
        source_kind: "corporate",
      },
    ]);
    mockedFacets.mockResolvedValue({
      provinces: [],
      locations: [],
      categories: [],
      sectors: [],
      departments: [],
      procurement_types: [],
      source_ids: [1, 7],
    });
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    fireEvent.click(screen.getByLabelText("Filter by sources"));
    const panel = screen.getByRole("group", { name: "Source options" });

    fireEvent.click(within(panel).getByRole("button", { name: "Select all" }));
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        { ...defaultBrowseParams, sourceIds: [1, 7] },
        expect.anything(),
      ),
    );

    fireEvent.click(within(panel).getByRole("button", { name: "Clear" }));
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        { ...defaultBrowseParams, sourceIds: undefined },
        expect.anything(),
      ),
    );

    // "Clear all filters" resets the Sources filter too.
    fireEvent.click(within(panel).getByRole("button", { name: "Select all" }));
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        { ...defaultBrowseParams, sourceIds: [1, 7] },
        expect.anything(),
      ),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Clear all filters" }),
    );
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        defaultBrowseParams,
        expect.anything(),
      ),
    );
  });

  it("offers only cities from /facets with their counts", async () => {
    mockedFacets.mockResolvedValue({
      provinces: ["Sindh"],
      locations: ["Karachi"],
      categories: [],
      sectors: [],
      departments: [],
      procurement_types: [],
      source_ids: [1],
      counts: { locations: { Karachi: 24 } },
    });
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );

    // The province filter is gone; the city filter stays and is facet-driven.
    expect(
      screen.queryByLabelText("Filter by province"),
    ).not.toBeInTheDocument();

    const cityInput = screen.getByRole("combobox", { name: "Filter by city" });
    fireEvent.focus(cityInput);
    expect(
      await screen.findByRole("option", { name: "Karachi (24)" }),
    ).toBeInTheDocument();
    // A city with zero matching tenders is never offered.
    expect(
      screen.queryByRole("option", { name: /Quetta/ }),
    ).not.toBeInTheDocument();

    // manual typing keeps the city value editable
    fireEvent.change(cityInput, { target: { value: "Kar" } });
    expect(cityInput).toHaveValue("Kar");
  });

  it("pages through results with Next", async () => {
    mockedList.mockResolvedValue({ ...page, total: 21 });
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    fireEvent.click(screen.getByRole("button", { name: /Next/ }));
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        { ...defaultBrowseParams, offset: 20 },
        expect.anything(),
      ),
    );
    expect(screen.getByText("Showing 21–21 of 21")).toBeInTheDocument();
  });
});

describe("App filter details", () => {
  it("keeps only the requested filters in the bar", async () => {
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    expect(screen.queryByLabelText("Filter by buyer")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Filter by status")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Words to exclude")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Deadline from")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Deadline to")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Filter by sources")).toBeInTheDocument();
    expect(screen.getByLabelText("Filter by city")).toBeInTheDocument();
    expect(screen.getByLabelText("Filter by industry")).toBeInTheDocument();
    expect(screen.getByLabelText("Filter by category")).toBeInTheDocument();
    expect(screen.getByLabelText("Filter by department")).toBeInTheDocument();
    expect(screen.getByLabelText("Filter by procurement type")).toBeInTheDocument();
  });

  it("keeps the active filters in the URL (shareable view)", async () => {
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    const city = screen.getByLabelText("Filter by city");
    fireEvent.change(city, { target: { value: "kar" } });
    fireEvent.click(await screen.findByRole("option", { name: "Karachi" }));
    await waitFor(() =>
      expect(window.location.hash).toContain("city=Karachi"),
    );
  });
});

describe("App search mode", () => {
  it("submits a search and shows ranked hits with snippets", async () => {
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    fireEvent.change(screen.getByLabelText("Search tenders"), {
      target: { value: "medical" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
    expect(
      await screen.findByText("supply of medical equipment and furniture"),
    ).toBeInTheDocument();
    expect(mockedSearch).toHaveBeenCalledWith(
      "medical",
      expect.objectContaining({ limit: 20, offset: 0 }),
      expect.anything(),
    );
  });

  it("keeps the active filters applied to the keyword search", async () => {
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    const city = screen.getByLabelText("Filter by city");
    fireEvent.focus(city);
    fireEvent.change(city, { target: { value: "kar" } });
    fireEvent.click(await screen.findByRole("option", { name: "Karachi" }));
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        { ...defaultBrowseParams, location: "Karachi" },
        expect.anything(),
      ),
    );
    fireEvent.change(screen.getByLabelText("Search tenders"), {
      target: { value: "medical" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
    await waitFor(() =>
      expect(mockedSearch).toHaveBeenLastCalledWith(
        "medical",
        expect.objectContaining({ location: "Karachi", limit: 20, offset: 0 }),
        expect.anything(),
      ),
    );
    expect(screen.getByLabelText("Filter by city")).toBeEnabled();
  });

  it("narrows every filter option to the keyword's matching tenders", async () => {
    mockedFacets.mockImplementation(async (params = {}) =>
      params.q
        ? {
            provinces: ["Punjab"],
            locations: ["Lahore"],
            categories: ["it equipment"],
            sectors: ["it & telecom"],
            departments: ["information technology"],
            procurement_types: ["goods"],
            source_ids: [1],
          }
        : {
            provinces: ["Punjab", "Sindh"],
            locations: ["Karachi", "Lahore"],
            categories: [],
            sectors: [],
            departments: [],
            procurement_types: ["goods", "works", "services"],
            source_ids: [1],
          },
    );
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    fireEvent.change(screen.getByLabelText("Search tenders"), {
      target: { value: "laptop" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
    await waitFor(() =>
      expect(mockedFacets).toHaveBeenLastCalledWith(
        expect.objectContaining({ q: "laptop" }),
        expect.anything(),
      ),
    );
    // Only the values the keyword's tenders carry stay offered.
    expect(
      screen.getByRole("option", { name: "Information Technology" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: "Works & Services" }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("option", { name: "goods" })).toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: "works" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: "Construction" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "IT & Telecom" }),
    ).toBeInTheDocument();
  });

  it("clears a search and returns to the browse list", async () => {
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    fireEvent.change(screen.getByLabelText("Search tenders"), {
      target: { value: "medical" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
    await screen.findByText("supply of medical equipment and furniture");
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(
      await screen.findByText("Showing 1–2 of 2"),
    ).toBeInTheDocument();
    expect(mockedList).toHaveBeenLastCalledWith(
      defaultBrowseParams,
      expect.anything(),
    );
  });
});

describe("App detail view", () => {
  it("opens a detail view from a row and returns to the list", async () => {
    mockedGet.mockResolvedValue(detail);
    render(<App />);
    fireEvent.click(
      await screen.findByText(
        "Supply of laboratory equipment for district hospital",
      ),
    );
    expect(await screen.findByText("Documents (1)")).toBeInTheDocument();
    expect(screen.getByText(/tender\.pdf/)).toBeInTheDocument();
    expect(mockedGet).toHaveBeenCalledWith(2, expect.anything());
    expect(mockedGetDuplicates).toHaveBeenCalledWith(2, expect.anything());
    fireEvent.click(screen.getByRole("button", { name: /Back to list/i }));
    expect(await screen.findByText("Showing 1–2 of 2")).toBeInTheDocument();
  });

  it("fetches tender details and documents in stages", async () => {
    mockedGet
      .mockResolvedValueOnce(detail)
      .mockResolvedValue({
        ...detail,
        fetched_details: [
          {
            label: "Bid Security",
            value: "PKR 100,000",
            source_url:
              "https://epms.ppra.gov.pk/public/tenders/tender-details/TS0000015263E",
            fetched_at: "2026-12-18T10:00:00+00:00",
          },
        ],
        documents: [
          {
            id: 1,
            url: "https://epms.ppra.gov.pk/pdf?file=tender.pdf",
            filename: "tender.pdf",
            mime_type: "application/pdf",
            byte_size: 2048,
            content_hash: "abcdef1234567890",
            page_count: 3,
            extraction_method: "text",
            extraction_status: "ok",
            access_status: "ok",
            stored: true,
            warnings: ["Page 2 had no text"],
          },
        ],
      });
    render(<App />);
    fireEvent.click(
      await screen.findByText(
        "Supply of laboratory equipment for district hospital",
      ),
    );
    expect(
      screen.queryByRole("button", { name: "Analyze this tender" }),
    ).not.toBeInTheDocument();
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Fetch documents & details",
      }),
    );
    expect(
      await screen.findByText("Details found on the tender page"),
    ).toBeInTheDocument();
    expect(await screen.findByText("PKR 100,000")).toBeInTheDocument();
    expect(await screen.findByText("tender.pdf")).toBeInTheDocument();
    expect(screen.getByText(/Page 2 had no text/)).toBeInTheDocument();
    expect(screen.getByText("Fetch complete")).toBeInTheDocument();
    expect(mockedStartFetch).toHaveBeenCalledWith(2, false);
    expect(mockedFetchDocument).toHaveBeenCalledWith(2, "run-1", 0);
    expect(mockedFinishFetch).toHaveBeenCalledWith(2, "run-1");
  });

  it("asks the tender chatbot from a quick button and links citations", async () => {
    mockedGet.mockResolvedValue(detail);
    render(<App />);
    fireEvent.click(
      await screen.findByText(
        "Supply of laboratory equipment for district hospital",
      ),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Bid security" }),
    );
    expect(
      await screen.findByText("The bid security is PKR 100,000."),
    ).toBeInTheDocument();
    expect(mockedAsk).toHaveBeenCalledWith(2, "What is the bid security?");
    expect(
      screen.getByRole("link", { name: /stored file/ }),
    ).toHaveAttribute("href", "/api/documents/1/file");
  });

  it("shows the disabled message when analysis is off", async () => {
    mockedGet.mockResolvedValue(detail);
    mockedGetTenderAnalysis.mockRejectedValue(
      new api.ApiError(404, "Not Found"),
    );
    render(<App />);
    fireEvent.click(
      await screen.findByText(
        "Supply of laboratory equipment for district hospital",
      ),
    );
    expect(
      await screen.findByText("Analysis is not enabled on this server"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: "Fetch documents & details",
      }),
    ).not.toBeInTheDocument();
  });

  it("shows an error banner when the API fails", async () => {
    mockedList.mockRejectedValue(new api.ApiError(500, "Internal database error."));
    render(<App />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "API error 500: Internal database error.",
    );
  });
});

describe("App notifications page", () => {
  it("renders new and closing-soon feeds from the nav link", async () => {
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    fireEvent.click(screen.getByRole("button", { name: "Notifications" }));
    expect(
      await screen.findByText("Installation of solar panels at district court"),
    ).toBeInTheDocument();
    expect(mockedNotifications).toHaveBeenCalledWith(
      7,
      20,
      expect.anything(),
      undefined,
    );
  });
});
describe("Strict facets, stale selections, chips and empty state", () => {
  it("re-validates selected values against new facets and clears invalid ones with a notice", async () => {
    window.location.hash = "#/tenders?city=Lahore";
    mockedFacets.mockResolvedValue({
      provinces: [],
      locations: ["Karachi"],
      categories: [],
      sectors: [],
      departments: [],
      procurement_types: [],
      source_ids: [1],
      counts: { locations: { Karachi: 2 } },
    });
    render(<App />);
    expect(
      await screen.findByText("City 'Lahore' cleared: no matching tenders"),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        expect.objectContaining({ location: undefined }),
        expect.anything(),
      ),
    );
  });

  it("shows option counts and hides zero-result options", async () => {
    mockedFacets.mockResolvedValue({
      provinces: [],
      locations: ["Lahore"],
      categories: ["it equipment"],
      sectors: ["it & telecom"],
      departments: ["information technology"],
      procurement_types: ["goods"],
      source_ids: [1],
      counts: {
        locations: { Lahore: 24 },
        sectors: { "it & telecom": 5 },
        categories: { "it equipment": 4 },
        departments: { "information technology": 5 },
        procurement_types: { goods: 7 },
        source_ids: { "1": 24 },
      },
    });
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    expect(
      await screen.findByRole("option", { name: "IT & Telecom (5)" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "goods (7)" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: /Quetta/ }),
    ).not.toBeInTheDocument();
    const city = screen.getByRole("combobox", { name: "Filter by city" });
    fireEvent.focus(city);
    expect(
      await screen.findByRole("option", { name: "Lahore (24)" }),
    ).toBeInTheDocument();
  });

  it("shows active-filter chips, an empty state and removes a filter", async () => {
    window.location.hash = "#/tenders?city=Lahore";
    mockedFacets.mockResolvedValue({
      provinces: [],
      locations: ["Lahore"],
      categories: [],
      sectors: ["it & telecom"],
      departments: [],
      procurement_types: [],
      source_ids: [1],
      counts: { locations: { Lahore: 24 }, sectors: { "it & telecom": 3 } },
    });
    mockedList.mockResolvedValue({ total: 0, limit: 20, offset: 0, opportunities: [] });
    render(<App />);
    expect(await screen.findByText("No tenders match")).toBeInTheDocument();
    expect(screen.getAllByText(/City: Lahore/).length).toBeGreaterThan(0);
    expect(
      screen.getAllByRole("button", { name: "Remove City: Lahore" }).length,
    ).toBeGreaterThan(0);
    fireEvent.click(
      screen.getAllByRole("button", { name: "Remove City: Lahore" })[0],
    );
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        expect.objectContaining({ location: undefined }),
        expect.anything(),
      ),
    );
    expect(screen.getByRole("button", { name: "Clear all" })).toBeInTheDocument();
  });

  it("shows 'Try fewer words' for a zero-result keyword search", async () => {
    mockedSearch.mockResolvedValue({
      query: "xyzzy",
      total: 0,
      limit: 20,
      offset: 0,
      results: [],
    });
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    fireEvent.change(screen.getByLabelText("Search tenders"), {
      target: { value: "xyzzy" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
    expect(await screen.findByText("No tenders match")).toBeInTheDocument();
    expect(screen.getByText(/Try fewer words/)).toBeInTheDocument();
  });

  it("highlights matched words in snippets and marks tenders new for 24 hours", async () => {
    mockedList.mockResolvedValue({
      total: 1,
      limit: 20,
      offset: 0,
      opportunities: [
        makeOpportunity({
          id: 9,
          title: "Fresh laptop supply",
          first_seen_at: new Date().toISOString(),
        }),
      ],
    });
    render(<App />);
    expect(await screen.findByText("Fresh laptop supply")).toBeInTheDocument();
    expect(screen.getByText("New")).toBeInTheDocument();

    mockedSearch.mockResolvedValue({
      query: "medical",
      total: 1,
      limit: 20,
      offset: 0,
      results: [
        {
          ...searchPage.results[0],
          snippet: "supply of [medical] equipment",
        },
      ],
    });
    fireEvent.change(screen.getByLabelText("Search tenders"), {
      target: { value: "medical" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
    expect(await screen.findByText("medical")).toBeInTheDocument();
  });

  it("an aborted request never hides the loading state of the newer request", async () => {
    let resolveList!: (value: OpportunityPage) => void;
    let resolveSearch!: (value: SearchPage) => void;
    mockedList.mockImplementationOnce(
      () =>
        new Promise<OpportunityPage>((resolve) => {
          resolveList = resolve;
        }),
    );
    mockedSearch.mockImplementationOnce(
      () =>
        new Promise<SearchPage>((resolve) => {
          resolveSearch = resolve;
        }),
    );
    render(<App />);
    expect(screen.getByText("Loading…")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Search tenders"), {
      target: { value: "medical" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
    await waitFor(() => expect(mockedSearch).toHaveBeenCalled());
    // Resolve the aborted browse request: the newer search request is
    // still pending, so the spinner must stay visible.
    resolveList(page);
    await waitFor(() => expect(mockedSearch).toHaveBeenCalled());
    expect(screen.getByText("Loading…")).toBeInTheDocument();
    resolveSearch({
      query: "medical",
      total: 1,
      limit: 20,
      offset: 0,
      results: [{ ...searchPage.results[0], title: "Medical result row" }],
    });
    expect(await screen.findByText("Medical result row")).toBeInTheDocument();
  });
});

describe("App list rows show the source link and document links", () => {
  it("shows both the tender page and one link per document", async () => {
    mockedList.mockResolvedValue({
      total: 2,
      limit: 20,
      offset: 0,
      opportunities: [
        makeOpportunity({
          id: 1,
          title: "Tender with two documents",
          documents: [
            { url: "https://example.gov.pk/docs/boq.pdf", filename: "boq.pdf" },
            {
              url: "https://example.gov.pk/docs/specs.pdf",
              filename: "specs.pdf",
            },
          ],
          document_count: 2,
        }),
        makeOpportunity({
          id: 2,
          title: "Tender with no documents",
          documents: [],
          document_count: 0,
        }),
      ],
    });
    render(<App />);

    // Row 1: the source link is present and the documents sit beside it.
    const rows = await screen.findAllByRole("row");
    const withDocs = rows[1];
    const sourceLink = within(withDocs).getByRole("link", {
      name: /Tender page/,
    });
    expect(sourceLink).toHaveAttribute(
      "href",
      "https://epms.ppra.gov.pk/public/tenders/tender-details/TS0000015263E",
    );
    expect(sourceLink).toHaveAttribute("target", "_blank");
    expect(sourceLink).toHaveAttribute("rel", "noreferrer");

    const boq = within(withDocs).getByRole("link", { name: /boq\.pdf/ });
    expect(boq).toHaveAttribute("href", "https://example.gov.pk/docs/boq.pdf");
    expect(boq).toHaveAttribute("target", "_blank");
    expect(boq).toHaveAttribute("rel", "noreferrer");
    expect(
      within(withDocs).getByRole("link", { name: /specs\.pdf/ }),
    ).toHaveAttribute("href", "https://example.gov.pk/docs/specs.pdf");

    // Row 2: no documents, so the source link is the only link.
    const withoutDocs = rows[2];
    expect(
      within(withoutDocs).getByRole("link", { name: /Tender page/ }),
    ).toHaveAttribute(
      "href",
      "https://epms.ppra.gov.pk/public/tenders/tender-details/TS0000015263E",
    );
    expect(within(withoutDocs).queryAllByRole("link")).toHaveLength(1);
  });

  it("keeps the row click off the source and document links", async () => {
    mockedList.mockResolvedValue({
      total: 1,
      limit: 20,
      offset: 0,
      opportunities: [
        makeOpportunity({
          id: 7,
          title: "Tender with one document",
          documents: [
            { url: "https://example.gov.pk/docs/boq.pdf", filename: "boq.pdf" },
          ],
          document_count: 1,
        }),
      ],
    });
    render(<App />);

    const sourceLink = await screen.findByRole("link", {
      name: /Tender page/,
    });
    const hashBefore = window.location.hash;
    fireEvent.click(sourceLink);
    fireEvent.click(screen.getByRole("link", { name: /boq\.pdf/ }));
    // Neither click may bubble up to the row and open the detail view.
    expect(window.location.hash).toBe(hashBefore);
    expect(mockedGet).not.toHaveBeenCalled();
  });

  it("shows +N more when the API returned fewer documents than exist", async () => {
    mockedGet.mockResolvedValue(detail);
    mockedList.mockResolvedValue({
      total: 1,
      limit: 20,
      offset: 0,
      opportunities: [
        makeOpportunity({
          id: 2,
          title: "Tender with five documents",
          documents: [
            { url: "https://example.gov.pk/docs/a.pdf", filename: "a.pdf" },
            { url: "https://example.gov.pk/docs/b.pdf", filename: "b.pdf" },
            { url: "https://example.gov.pk/docs/c.pdf", filename: "c.pdf" },
          ],
          document_count: 5,
        }),
      ],
    });
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "+2 more" }));
    expect(await screen.findByText("Documents (1)")).toBeInTheDocument();
    expect(mockedGet).toHaveBeenCalledWith(2, expect.anything());
  });
});

describe("App detail view source link and deadline", () => {
  it("shows the tender page next to the documents", async () => {
    mockedGet.mockResolvedValue(detail);
    render(<App />);
    fireEvent.click(
      await screen.findByText(
        "Supply of laboratory equipment for district hospital",
      ),
    );
    expect(await screen.findByText("Documents (1)")).toBeInTheDocument();
    const sourceLink = screen.getByRole("link", { name: /Tender page/ });
    expect(sourceLink).toHaveAttribute(
      "href",
      "https://epms.ppra.gov.pk/public/tenders/tender-details/TS0000015263E",
    );
    expect(sourceLink).toHaveAttribute("target", "_blank");
    expect(sourceLink).toHaveAttribute("rel", "noreferrer");
    // The document link is a separate link, not a replacement.
    expect(
      screen.getByRole("link", { name: /tender\.pdf/ }),
    ).toHaveAttribute("href", "https://epms.ppra.gov.pk/pdf?file=tender.pdf");
  });

  it("drops the industry correction row from the detail page", async () => {
    mockedGet.mockResolvedValue(detail);
    render(<App />);
    fireEvent.click(
      await screen.findByText(
        "Supply of laboratory equipment for district hospital",
      ),
    );
    expect(await screen.findByText("Documents (1)")).toBeInTheDocument();
    expect(screen.queryByText(/Industry:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Wrong industry/)).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: /Correct industry/i }))
      .not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Report$/ })).not.toBeInTheDocument();
  });

  it("prints the same day count as the badge for a 1.4 day deadline", async () => {
    const now = Date.now();
    // 1 day 9.6 hours out: the badge says "2 days left", so the
    // countdown text must say "2 days remaining" too.
    const deadline = new Date(now + 1.4 * 24 * 60 * 60 * 1000).toISOString();
    mockedGet.mockResolvedValue({ ...detail, deadline });
    render(<App />);
    fireEvent.click(
      await screen.findByText(
        "Supply of laboratory equipment for district hospital",
      ),
    );
    expect(await screen.findByText("2 days left")).toBeInTheDocument();
    expect(screen.getByText("2 days remaining")).toBeInTheDocument();
  });
});
