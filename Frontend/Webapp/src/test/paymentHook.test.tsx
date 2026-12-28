import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import Payment from "@/pages/Payment";

const mockUseUser = vi.fn(() => ({
  user: { name: "Alice", email: "alice@test.com" },
  refreshOrders: vi.fn(),
  tableNumber: "9",
}));

vi.mock("@/contexts/UserContext", () => ({
  useUser: () => mockUseUser(),
}));

vi.mock("@/contexts/CartContext", () => ({
  useCart: () => ({
    clearCart: vi.fn(),
  }),
}));

vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({
    toast: vi.fn(),
  }),
}));

function StateSwitcher() {
  const navigate = useNavigate();
  return (
    <>
      <button onClick={() => navigate("/payment", { state: {} })}>
        Clear Table State
      </button>
      <Payment />
    </>
  );
}

describe("Payment unconditional useUser hook", () => {
  it("renders cleanly when transitioning from state tableNumber to fallback user tableNumber", () => {
    mockUseUser.mockClear();

    const { getByText } = render(
      <MemoryRouter
        initialEntries={[
          {
            pathname: "/payment",
            state: {
              totalAmount: 500,
              subtotal: 476,
              taxes: 24,
              cartItems: [],
              tableNumber: "5",
            },
          },
        ]}
      >
        <Routes>
          <Route path="/payment" element={<StateSwitcher />} />
        </Routes>
      </MemoryRouter>
    );

    const initialCalls = mockUseUser.mock.calls.length;
    expect(screen.getByText("Payment")).toBeTruthy();

    fireEvent.click(getByText("Clear Table State"));

    // Hook must be called cleanly on re-render with no hook-order error
    expect(mockUseUser.mock.calls.length).toBeGreaterThan(initialCalls);
  });
});
