import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import ChatbotPage from "@/pages/ChatbotPage";
import { api } from "@/api";

let mockTableNumber = "4";
const mockClearCart = vi.fn();

vi.mock("@/contexts/UserContext", () => ({
  useUser: () => ({
    isLoggedIn: false,
    guestName: "Guest",
    phoneNumber: "",
    profile: { id: "", name: "", email: "", phone: "" },
    authToken: null,
    tableNumber: mockTableNumber,
  }),
}));

vi.mock("@/contexts/CartContext", () => ({
  useCart: () => ({
    items: [],
    addItem: vi.fn(),
    updateQuantity: vi.fn(),
    clearCart: mockClearCart,
  }),
}));

vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({
    toast: vi.fn(),
  }),
}));

vi.mock("@/components/ChatInput", () => ({
  ChatInput: ({ onSend, disabled }: { onSend: (text: string) => void; disabled?: boolean }) => (
    <div>
      <button onClick={() => onSend("order pizza")} data-testid="send-order">
        Send Order
      </button>
      <button onClick={() => onSend("modify order")} data-testid="send-modify">
        Send Modify
      </button>
      <button onClick={() => onSend("confirm")} disabled={false} data-testid="send-confirm">
        Send Confirm
      </button>
      <span data-testid="input-disabled">{String(Boolean(disabled))}</span>
    </div>
  ),
}));

vi.mock("@/components/SessionControls", () => ({
  SessionControls: ({ onStartNew }: { onStartNew?: () => void }) => (
    <button onClick={onStartNew} data-testid="start-new-chat">
      Start New Chat
    </button>
  ),
}));

describe("ChatbotPage draft-scoped idempotency & double-submit protection", () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    mockTableNumber = "4";
    mockClearCart.mockClear();
    window.HTMLElement.prototype.scrollIntoView = vi.fn();
    vi.spyOn(window, "confirm").mockReturnValue(true);
    vi.spyOn(api, "placeOrder");
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  const renderPage = () =>
    render(
      <MemoryRouter>
        <ChatbotPage />
      </MemoryRouter>
    );

  it("reuses the same idempotency_key on failed retry, clears on success, and generates a new key for a new/changed draft", async () => {
    const draft1 = [
      { item_id: "ITEM_1", name: "Margherita Pizza", quantity: 2, unit_price: 250 },
    ];
    const draft2 = [
      { item_id: "ITEM_1", name: "Margherita Pizza", quantity: 3, unit_price: 250 },
    ];

    globalThis.fetch = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          response: "Draft ready",
          order_draft: draft1,
          order_draft_updated: true,
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          response: "Updated draft",
          order_draft: draft2,
          order_draft_updated: true,
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          response: "New draft ready",
          order_draft: draft2,
          order_draft_updated: true,
        }),
      });

    // 1. Trigger draft1
    renderPage();
    fireEvent.click(screen.getByTestId("send-order"));
    await waitFor(() => expect(screen.getByText("Confirm & Place Order")).toBeTruthy());

    // 2. First submit fails -> draft and key must be preserved
    vi.mocked(api.placeOrder).mockRejectedValueOnce(new Error("Network timeout"));
    fireEvent.click(screen.getByText("Confirm & Place Order"));
    await waitFor(() => expect(api.placeOrder).toHaveBeenCalledTimes(1));
    expect(screen.getByText("Confirm & Place Order")).toBeTruthy();

    const firstPayload = vi.mocked(api.placeOrder).mock.calls[0][0];

    // 3. Retry same draft -> must reuse exact same idempotency_key and payload
    vi.mocked(api.placeOrder).mockRejectedValueOnce(new Error("Still failing"));
    fireEvent.click(screen.getByText("Confirm & Place Order"));
    await waitFor(() => expect(api.placeOrder).toHaveBeenCalledTimes(2));

    const retryPayload = vi.mocked(api.placeOrder).mock.calls[1][0];
    expect(retryPayload.idempotency_key).toBe(firstPayload.idempotency_key);
    expect(retryPayload).toEqual(firstPayload);

    // 4. Modify draft -> must receive a NEW idempotency_key
    fireEvent.click(screen.getByTestId("send-modify"));
    await waitFor(() => expect(screen.getByText(/× 3/)).toBeTruthy());

    vi.mocked(api.placeOrder).mockResolvedValueOnce({
      status: "success",
      order_id: "Ord_0001",
    });
    fireEvent.click(screen.getByText("Confirm & Place Order"));
    await waitFor(() => expect(api.placeOrder).toHaveBeenCalledTimes(3));

    const modifiedPayload = vi.mocked(api.placeOrder).mock.calls[2][0];
    expect(modifiedPayload.idempotency_key).not.toBe(firstPayload.idempotency_key);

    // Draft is cleared after confirmed success
    await waitFor(() => expect(screen.queryByText("Confirm & Place Order")).toBeNull());

    // 5. Starting a new identical draft after success generates a NEW key
    fireEvent.click(screen.getByTestId("send-order"));
    await waitFor(() => expect(screen.getByText("Confirm & Place Order")).toBeTruthy());

    vi.mocked(api.placeOrder).mockResolvedValueOnce({
      status: "success",
      order_id: "Ord_0002",
    });
    fireEvent.click(screen.getByText("Confirm & Place Order"));
    await waitFor(() => expect(api.placeOrder).toHaveBeenCalledTimes(4));

    const newOrderPayload = vi.mocked(api.placeOrder).mock.calls[3][0];
    expect(newOrderPayload.idempotency_key).not.toBe(modifiedPayload.idempotency_key);
  }, 15000);

  it("prevents rapid double-click and typed confirm while submission is in flight", async () => {
    globalThis.fetch = vi.fn().mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        response: "Draft ready",
        order_draft: [
          { item_id: "ITEM_1", name: "Margherita Pizza", quantity: 1, unit_price: 250 },
        ],
        order_draft_updated: true,
      }),
    });

    let resolveOrder!: (val: any) => void;
    vi.mocked(api.placeOrder).mockImplementationOnce(
      () => new Promise(res => { resolveOrder = res; })
    );

    renderPage();
    fireEvent.click(screen.getByTestId("send-order"));
    await waitFor(() => expect(screen.getByText("Confirm & Place Order")).toBeTruthy());

    const btn = screen.getByText("Confirm & Place Order");
    fireEvent.click(btn);
    fireEvent.click(btn);
    fireEvent.click(screen.getByTestId("send-confirm"));

    expect(api.placeOrder).toHaveBeenCalledTimes(1);

    resolveOrder({ status: "success", order_id: "Ord_0009" });
    await waitFor(() => expect(screen.queryByText("Confirm & Place Order")).toBeNull());
  });

  it("generates a new idempotency_key if table number changes after failure", async () => {
    const draft = [
      { item_id: "ITEM_1", name: "Margherita Pizza", quantity: 1, unit_price: 250 },
    ];
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        response: "Draft ready",
        order_draft: draft,
        order_draft_updated: true,
      }),
    });

    const { rerender } = renderPage();
    fireEvent.click(screen.getByTestId("send-order"));
    await waitFor(() => expect(screen.getByText("Confirm & Place Order")).toBeTruthy());

    vi.mocked(api.placeOrder).mockRejectedValueOnce(new Error("timeout"));
    fireEvent.click(screen.getByText("Confirm & Place Order"));
    await waitFor(() => expect(api.placeOrder).toHaveBeenCalledTimes(1));
    const firstPayload = vi.mocked(api.placeOrder).mock.calls[0][0];
    expect(Object.isFrozen(firstPayload)).toBe(true);

    // Change tableNumber before retry
    mockTableNumber = "7";
    rerender(
      <MemoryRouter>
        <ChatbotPage />
      </MemoryRouter>
    );
    vi.mocked(api.placeOrder).mockResolvedValueOnce({ status: "success", order_id: "Ord_0010" });
    fireEvent.click(screen.getByText("Confirm & Place Order"));
    await waitFor(() => expect(api.placeOrder).toHaveBeenCalledTimes(2));

    const secondPayload = vi.mocked(api.placeOrder).mock.calls[1][0];
    expect(secondPayload.table_number).toBe("7");
    expect(secondPayload.idempotency_key).not.toBe(firstPayload.idempotency_key);
  });

  it("clears draft and idempotency state on session reset without clearing main cart", async () => {
    globalThis.fetch = vi
      .fn()
      .mockResolvedValue({
        ok: true,
        json: async () => ({
          response: "Draft ready",
          order_draft: [
            { item_id: "ITEM_1", name: "Margherita Pizza", quantity: 1, unit_price: 250 },
          ],
          order_draft_updated: true,
        }),
      });

    renderPage();
    fireEvent.click(screen.getByTestId("send-order"));
    await waitFor(() => expect(screen.getByText("Confirm & Place Order")).toBeTruthy());

    // Start new session resets draft & does not call CartContext.clearCart()
    fireEvent.click(screen.getByTestId("start-new-chat"));
    await waitFor(() => expect(screen.queryByText("Confirm & Place Order")).toBeNull());
    expect(mockClearCart).not.toHaveBeenCalled();

    // New draft after reset gets a fresh idempotency_key
    fireEvent.click(screen.getByTestId("send-order"));
    await waitFor(() => expect(screen.getByText("Confirm & Place Order")).toBeTruthy());
    vi.mocked(api.placeOrder).mockResolvedValueOnce({ status: "success", order_id: "Ord_0011" });
    fireEvent.click(screen.getByText("Confirm & Place Order"));
    await waitFor(() => expect(api.placeOrder).toHaveBeenCalledTimes(1));
  });

  it("does not clear a newer draft updated while a submission is in flight", async () => {
    globalThis.fetch = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          response: "Draft 1",
          order_draft: [
            { item_id: "ITEM_1", name: "Margherita Pizza", quantity: 1, unit_price: 250 },
          ],
          order_draft_updated: true,
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          response: "Draft 2",
          order_draft: [
            { item_id: "ITEM_2", name: "Garlic Bread", quantity: 2, unit_price: 120 },
          ],
          order_draft_updated: true,
        }),
      });

    let resolveFirst!: (val: any) => void;
    vi.mocked(api.placeOrder).mockImplementationOnce(
      () => new Promise(res => { resolveFirst = res; })
    );

    renderPage();
    fireEvent.click(screen.getByTestId("send-order"));
    await waitFor(() => expect(screen.getByText("Confirm & Place Order")).toBeTruthy());

    // Start in-flight confirmation for Draft 1
    fireEvent.click(screen.getByText("Confirm & Place Order"));
    expect(api.placeOrder).toHaveBeenCalledTimes(1);

    // Draft 2 arrives while Draft 1 submission is still in flight
    fireEvent.click(screen.getByTestId("send-modify"));
    await waitFor(() => expect(screen.getByText("Garlic Bread")).toBeTruthy());

    // Draft 1 resolves -> MUST NOT clear Draft 2
    resolveFirst({ status: "success", order_id: "Ord_0012" });
    await waitFor(() => expect(screen.getByText("Garlic Bread")).toBeTruthy());
    expect(screen.getByText("Confirm & Place Order")).toBeTruthy();
  });
});
