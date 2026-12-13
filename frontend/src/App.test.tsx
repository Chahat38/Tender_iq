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
  AiAnalysis,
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
  listLocations: vi.fn(),
  listCoverage: vi.fn(),
  getFacets: vi.fn(),
  getOpportunity: vi.fn(),
  getDuplicates: vi.fn(),
  getNotifications: vi.fn(),
  searchOpportunities: vi.fn(),
  aiAnalyze: vi.fn(),
  aiDedup: vi.fn(),
  aiGenerateRfp: vi.fn(),
  startTenderAnalysis: vi.fn(),
  getTenderAnalysis: vi.fn(),
  askTenderQuestion: vi.fn(),
}));

import * as api from "./api";
const mockedList = vi.mocked(api.listOpportunities);
const mockedListSources = vi.mocked(api.listSources);
const mockedListLocations = vi.mocked(api.listLocations);
const mockedListCoverage = vi.mocked(api.listCoverage);
const mockedFacets = vi.mocked(api.getFacets);
const mockedSearch = vi.mocked(api.searchOpportunities);
const mockedGet = vi.mocked(api.getOpportunity);
const mockedGetDuplicates = vi.mocked(api.getDuplicates);
const mockedNotifications = vi.mocked(api.getNotifications);
const mockedAnalyze = vi.mocked(api.aiAnalyze);
const mockedGetTenderAnalysis = vi.mocked(api.getTenderAnalysis);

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

const analysis: AiAnalysis = {
  opportunity_id: 2,
  llm_available: false,
  provider: "deterministic",
  model: null,
  prompt_version: "p2",
  category: "goods",
  subcategory: null,
  keywords: ["laboratory", "equipment"],
  procurement_type: "goods",
  requirements: ["Valid NTN certificate"],
  date_conflicts: [],
  summary: "Supply of laboratory equipment for district hospital.",
  fit_hints: ["Renewable energy suppliers likely relevant"],
  red_flags: ["Short submission window"],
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
  buyer: undefined,
  status: undefined,
  exclude: undefined,
  sort: "closing" as const,
  includeDuplicates: undefined,
  deadlineFrom: undefined,
  deadlineTo: undefined,
};

beforeEach(() => {
  window.location.hash = "";
  vi.resetAllMocks();
  mockedList.mockResolvedValue(page);
  mockedListSources.mockResolvedValue(sources);
  mockedListLocations.mockResolvedValue(["Karachi", "Lahore"]);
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
  mockedAnalyze.mockResolvedValue(analysis);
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

  it("lists every city and keeps the city field editable", async () => {
    mockedListLocations.mockResolvedValue(["Karachi", "Lahore", "Quetta"]);
    mockedFacets.mockResolvedValue({
      provinces: ["Sindh"],
      locations: ["Karachi"],
      categories: [],
      sectors: [],
      departments: [],
      procurement_types: [],
      source_ids: [1],
    });
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );

    // The province filter is gone; the city filter stays.
    expect(
      screen.queryByLabelText("Filter by province"),
    ).not.toBeInTheDocument();

    fireEvent.focus(screen.getByLabelText("Filter by city"));
    expect(
      await screen.findByRole("option", { name: "Quetta" }),
    ).toBeInTheDocument();

    // manual typing keeps the city value editable
    const cityInput = screen.getByRole("combobox", { name: "Filter by city" });
    fireEvent.change(cityInput, { target: { value: "Que" } });
    expect(cityInput).toHaveValue("Que");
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
  it("adds an exclude word as a chip and sends it to the API", async () => {
    render(<App />);
    await screen.findByText(
      "Re-tender for Maintenance Store Items SZHL FY 2026-27",
    );
    const input = screen.getByLabelText("Words to exclude");
    fireEvent.change(input, { target: { value: "tyres" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(
      await screen.findByLabelText("Remove exclude word tyres"),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        { ...defaultBrowseParams, exclude: ["tyres"] },
        expect.anything(),
      ),
    );
    fireEvent.click(screen.getByLabelText("Remove exclude word tyres"));
    await waitFor(() =>
      expect(mockedList).toHaveBeenLastCalledWith(
        defaultBrowseParams,
        expect.anything(),
      ),
    );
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

  it("runs AI analysis from the detail page", async () => {
    mockedGet.mockResolvedValue(detail);
    render(<App />);
    fireEvent.click(
      await screen.findByText(
        "Supply of laboratory equipment for district hospital",
      ),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Analyze this tender" }),
    );
    expect(
      await screen.findByText(
        "Supply of laboratory equipment for district hospital.",
      ),
    ).toBeInTheDocument();
    expect(mockedAnalyze).toHaveBeenCalledWith(2);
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
    expect(mockedNotifications).toHaveBeenCalledWith(7, 20, expect.anything());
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
