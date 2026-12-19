/** Offline unit tests for the typed API client (global fetch is stubbed). */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  fetchTenderDocument,
  finishTenderFetch,
  getDuplicates,
  getFacets,
  getNotifications,
  getOpportunity,
  listLocations,
  listOpportunities,
  listProcurementTypes,
  listSources,
  searchOpportunities,
  startTenderFetch,
} from "./api";

const fetchMock = vi.fn();

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  fetchMock.mockReset();
  vi.unstubAllGlobals();
});

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("listOpportunities", () => {
  it("requests the proxied endpoint with paging and source params", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ total: 0, limit: 20, offset: 40, opportunities: [] }),
    );
    const page = await listOpportunities({
      limit: 20,
      offset: 40,
      sourceIds: [2, 5],
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/opportunities?limit=20&offset=40&source_id=2&source_id=5",
      expect.objectContaining({ headers: { Accept: "application/json" } }),
    );
    expect(page.total).toBe(0);
  });

  it("omits absent filters from the query string", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ total: 0, limit: 20, offset: 0, opportunities: [] }),
    );
    await listOpportunities();
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/opportunities",
      expect.anything(),
    );
  });

  it("encodes dedup, sort and procurement-type parameters", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ total: 0, limit: 20, offset: 0, opportunities: [] }),
    );
    await listOpportunities({
      procurementType: "works",
      sort: "closing",
      includeDuplicates: true,
      deadlineFrom: "2026-10-01",
      deadlineTo: "2026-10-31",
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/opportunities?procurement_type=works&sort=closing&include_duplicates=true&deadline_from=2026-10-01&deadline_to=2026-10-31",
      expect.anything(),
    );
  });

  it("ignores date-only deadline bounds when the value is empty", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ total: 0, limit: 20, offset: 0, opportunities: [] }),
    );
    await listOpportunities({ deadlineFrom: "", deadlineTo: "" });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/opportunities",
      expect.anything(),
    );
  });
});

describe("listLocations", () => {
  it("asks for the complete city list", async () => {
    fetchMock.mockResolvedValue(jsonResponse(["Karachi"]));
    await listLocations();
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/locations?include_all=true",
      expect.anything(),
    );
  });
});

describe("source families", () => {
  it("repeats source_kind for both families", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ total: 0, limit: 20, offset: 0, opportunities: [] }),
    );
    await listOpportunities({ sourceKinds: ["government", "corporate"] });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/opportunities?source_kind=government&source_kind=corporate",
      expect.anything(),
    );
  });
});

describe("searchOpportunities", () => {
  it("encodes the query for GET /search", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ query: "solar power", total: 0, limit: 5, offset: 0, results: [] }),
    );
    await searchOpportunities("solar power", { limit: 5 });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/search?q=solar+power&limit=5",
      expect.anything(),
    );
  });

  it("sends the active browse filters with the keyword", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ query: "solar", total: 0, limit: 20, offset: 0, results: [] }),
    );
    await searchOpportunities("solar", {
      category: "civil works",
      sourceIds: [1, 2],
      sourceKinds: ["government"],
      deadlineFrom: "2026-12-01",
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/search?q=solar&category=civil+works&deadline_from=2026-12-01" +
        "&source_id=1&source_id=2&source_kind=government",
      expect.anything(),
    );
  });

  it("escapes query metacharacters so they cannot inject extra params", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ query: "a", total: 0, limit: 1, offset: 0, results: [] }),
    );
    await searchOpportunities("a&limit=999");
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/search?q=a%26limit%3D999",
      expect.anything(),
    );
  });
});

describe("getDuplicates", () => {
  it("loads sibling listings for one notice", async () => {
    fetchMock.mockResolvedValue(jsonResponse([{ id: 7, is_primary: false }]));
    const duplicates = await getDuplicates(7);
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/opportunities/7/duplicates",
      expect.objectContaining({ headers: { Accept: "application/json" } }),
    );
    expect(duplicates).toHaveLength(1);
    expect(duplicates[0].id).toBe(7);
  });
});

describe("getNotifications", () => {
  it("requests new and closing-soon buckets for a time window", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        generated_at: "2026-10-06T12:00:00+00:00",
        window_days: 7,
        new_tenders: [],
        new_total: 0,
        closing_soon: [],
        closing_total: 0,
      }),
    );
    await getNotifications(7, 20);
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/notifications?window_days=7&limit=20",
      expect.anything(),
    );
  });
});

describe("getFacets", () => {
  it("sends the active filters so the options follow them", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        provinces: [],
        locations: [],
        categories: [],
        sectors: [],
        departments: [],
        procurement_types: [],
        source_ids: [],
      }),
    );
    await getFacets({
      category: "civil works",
      sector: "it & telecom",
      sourceIds: [1],
      sourceKinds: ["government"],
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/facets?category=civil+works&sector=it+%26+telecom&source_id=1&source_kind=government",
      expect.anything(),
    );
  });
});

describe("listProcurementTypes", () => {
  it("loads the procurement-type facet", async () => {
    fetchMock.mockResolvedValue(jsonResponse(["goods", "works"]));
    const types = await listProcurementTypes();
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/procurement_types",
      expect.anything(),
    );
    expect(types).toEqual(["goods", "works"]);
  });
});

describe("tender fetch endpoints", () => {
  it("starts a staged fetch for one opportunity", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ run_id: "run-1", cached: false, candidates: [] }),
    );
    await startTenderFetch(2, false);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/opportunities/2/fetch/start");
    expect(init.method).toBe("POST");
    expect(init.headers).toMatchObject({ "Content-Type": "application/json" });
    expect(JSON.parse(String(init.body))).toEqual({ force: false });
  });

  it("fetches one candidate document of a run", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ run_id: "run-1", candidate_index: 1, status: "ok" }),
    );
    await fetchTenderDocument(2, "run-1", 1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/opportunities/2/fetch/document");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({
      run_id: "run-1",
      candidate_index: 1,
    });
  });

  it("finishes a staged fetch run", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ run_id: "run-1", status: "ready" }),
    );
    await finishTenderFetch(2, "run-1");
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/opportunities/2/fetch/finish");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({ run_id: "run-1" });
  });
});

describe("error handling", () => {
  it("raises ApiError carrying the server's detail on HTTP errors", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ detail: "opportunity 99 not found" }, 404),
    );
    const error = await getOpportunity(99).then(
      () => {
        throw new Error("expected the promise to reject");
      },
      (err: unknown) => err,
    );
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(404);
    expect((error as ApiError).detail).toBe("opportunity 99 not found");
  });

  it("falls back to the status text for non-JSON error bodies", async () => {
    fetchMock.mockResolvedValue(
      new Response("Bad Gateway", { status: 502, statusText: "Bad Gateway" }),
    );
    const error = await listSources().then(
      () => {
        throw new Error("expected the promise to reject");
      },
      (err: unknown) => err,
    );
    expect((error as ApiError).detail).toBe("Bad Gateway");
  });
});
