// The chat's API calls (DV-065) against a stubbed fetch, per contracts/openapi.yaml.
import { describe, expect, it, vi } from "vitest";
import { ApiError, createApiClient, retryAfterSeconds } from "./client";

function stub(status: number, body?: unknown, headers: Record<string, string> = {}) {
  return vi.fn(async (_url: string, _init?: RequestInit) =>
    new Response(body === undefined ? null : JSON.stringify(body), { status, headers }),
  );
}

describe("api client: messages and reviews", () => {
  it("postMessage sends a sim MessageIn and returns MessageAccepted", async () => {
    const f = stub(202, { message_id: "m-1", status: "queued" });
    const api = createApiClient({ baseUrl: "/api", fetch: f as unknown as typeof fetch });
    await expect(api.postMessage("hello", "tx-1")).resolves.toEqual({ message_id: "m-1", status: "queued" });
    const [url, init] = f.mock.calls[0];
    expect(url).toBe("/api/messages");
    expect(init?.method).toBe("POST");
    expect(JSON.parse(String(init?.body))).toEqual({
      source: "sim",
      author_id: "visitor",
      text: "hello",
      transaction_id: "tx-1",
      origin: "external",
    });
  });

  it("a refused message throws ApiError with the code and Retry-After", async () => {
    const f = stub(429, { code: "rate_limited", message: "Slow down a little." }, { "retry-after": "7" });
    const api = createApiClient({ baseUrl: "/api", fetch: f as unknown as typeof fetch });
    const err = await api.postMessage("hello", "tx-1").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).body?.code).toBe("rate_limited");
    expect(retryAfterSeconds(err)).toBe(7);
  });

  it("postReview resolves 200 and 409 with the ReviewResult", async () => {
    const ok = stub(200, { ghost_id: "G-1", result: "applied", decision_id: "D-004", version: 4 });
    const api = createApiClient({ baseUrl: "/api", fetch: ok as unknown as typeof fetch });
    await expect(api.postReview("G-1", "approve", "tx-2")).resolves.toMatchObject({ result: "applied", version: 4 });
    expect(ok.mock.calls[0][0]).toBe("/api/reviews/G-1");
    expect(JSON.parse(String(ok.mock.calls[0][1]?.body))).toMatchObject({ action: "approve", transaction_id: "tx-2", origin: "external" });

    const conflict = stub(409, { ghost_id: "G-1", result: "expired" });
    const api2 = createApiClient({ baseUrl: "/api", fetch: conflict as unknown as typeof fetch });
    await expect(api2.postReview("G-1", "approve", "tx-3")).resolves.toEqual({ ghost_id: "G-1", result: "expired" });
  });

  it("postReview throws on 404 and retryMessage hits the retry path", async () => {
    const api = createApiClient({ baseUrl: "/api", fetch: stub(404) as unknown as typeof fetch });
    await expect(api.postReview("G-9", "reject", "tx")).rejects.toMatchObject({ status: 404 });
    const f = stub(202);
    await createApiClient({ baseUrl: "/api", fetch: f as unknown as typeof fetch }).retryMessage("m-1");
    expect(f.mock.calls[0][0]).toBe("/api/messages/m-1/retry");
  });
});
