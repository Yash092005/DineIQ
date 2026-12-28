import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { fetchReviews } from "@/api";

describe("Dashboard authenticatedFetch localStorage hardening", () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  it("attaches Bearer token when dineiq_staff has a valid accessToken", async () => {
    localStorage.setItem(
      "dineiq_staff",
      JSON.stringify({ staffId: "Staff_0001", accessToken: "valid-jwt-token" })
    );
    const mockFetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => [],
    });
    globalThis.fetch = mockFetch;

    await fetchReviews();

    expect(mockFetch).toHaveBeenCalledTimes(1);
    const headers = mockFetch.mock.calls[0][1].headers as Headers;
    expect(headers.get("Authorization")).toBe("Bearer valid-jwt-token");
  });

  it("does not throw and omits Authorization header on malformed JSON", async () => {
    localStorage.setItem("dineiq_staff", "{broken-json");
    const mockFetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => [],
    });
    globalThis.fetch = mockFetch;

    await expect(fetchReviews()).resolves.toEqual([]);
    const headers = mockFetch.mock.calls[0][1].headers as Headers;
    expect(headers.get("Authorization")).toBeNull();
  });

  it("omits Authorization header when dineiq_staff is missing", async () => {
    const mockFetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => [],
    });
    globalThis.fetch = mockFetch;

    await fetchReviews();

    const headers = mockFetch.mock.calls[0][1].headers as Headers;
    expect(headers.get("Authorization")).toBeNull();
  });

  it("omits Authorization header when accessToken is invalid or blank", async () => {
    const invalidValues = [
      JSON.stringify({ accessToken: "" }),
      JSON.stringify({ accessToken: "   " }),
      JSON.stringify({ accessToken: 12345 }),
      JSON.stringify(null),
    ];

    const mockFetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => [],
    });
    globalThis.fetch = mockFetch;

    for (const raw of invalidValues) {
      localStorage.setItem("dineiq_staff", raw);
      await fetchReviews();
      const headers = mockFetch.mock.calls[mockFetch.mock.calls.length - 1][1].headers as Headers;
      expect(headers.get("Authorization")).toBeNull();
    }
  });
});
