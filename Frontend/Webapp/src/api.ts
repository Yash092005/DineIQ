import { API_BASE_URL } from "./config";


export const api = {
    // Fetch Menu (Personalized)
    fetchMenu: async (email: string) => {
        try {
            const response = await fetch(`${API_BASE_URL}/menu`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ customer_email: email }),
            });
            const data = await response.json();
            // Backend returns { "menu": { "status": "success", ... } }
            // We need to unwrap it for the frontend to access "status" directly
            return data.menu || data;
        } catch (error) {
            console.error("Fetch Menu Error:", error);
            return null;
        }
    },

    // Fetch Offers
    fetchOffers: async () => {
        try {
            const response = await fetch(`${API_BASE_URL}/offers`);
            return await response.json();
        } catch (error) {
            console.error("Fetch Offers Error:", error);
            return { offers: [] };
        }
    },

    // Save Preferences
    savePreferences: async (email: string, preferences: any) => {
        try {
            const response = await fetch(`${API_BASE_URL}/save-preferences`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ email, preferences }),
            });
            return await response.json();
        } catch (error) {
            console.error("Save Prefs Error:", error);
            return null;
        }
    },

    // Get Recommendations (Pairing)
    fetchRecommendations: async (email: string, itemId: string, skipPitch: boolean = false) => {
        try {
            const response = await fetch(`${API_BASE_URL}/item-addons`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ customer_email: email, item_id: itemId, skip_pitch: skipPitch }),
            });
            return await response.json();
        } catch (error) {
            console.error("Fetch Recs Error:", error);
            return null;
        }
    },

    // Get AI Pitch separately
    fetchAiPitch: async (itemName: string, category: string, recommendations: any[]) => {
        try {
            const response = await fetch(`${API_BASE_URL}/ai-pitch`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ item_name: itemName, category, recommendations }),
            });
            return await response.json();
        } catch (error) {
            console.error("Fetch AI Pitch Error:", error);
            return { ai_pitch: "Perfect pairing!" };
        }
    },

    // Get Pricing Strategy (Nudge)
    async getPricingStrategy(email: string, cartItems: any[]) {
        try {
            const res = await fetch(`${API_BASE_URL}/pricing-strategy`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ customer_email: email, cart_items: cartItems }),
            });
            return await res.json();
        } catch (e) {
            console.error("Pricing Strategy Error:", e);
            return null;
        }
    },

    async fetchUpsellItems() {
        try {
            const res = await fetch(`${API_BASE_URL}/upsell-items`);
            return await res.json();
        } catch (e) {
            console.error("Upsell Fetch Error:", e);
            return null;
        }
    },

    async fetchCoupons() {
        try {
            const res = await fetch(`${API_BASE_URL}/coupons`);
            return await res.json();
        } catch (e) {
            console.error("Coupon Fetch Error:", e);
            return null;
        }
    },

    async generateCombos(num: number = 3, customerId?: string) {
        try {
            const res = await fetch(`${API_BASE_URL}/generate-combos`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ num_combos: num, customer_id: customerId }),
            });
            return await res.json();
        } catch (e) {
            console.error("Combo Gen Error:", e);
            return null;
        }
    },

    async fetchOrderHistory(email: string) {
        try {
            const token = localStorage.getItem("dineiq_access_token");

            const res = await fetch(`${API_BASE_URL}/order-history/${email}`, {
                headers: {
                    ...(token ? { Authorization: `Bearer ${token}` } : {}),
                },
            });

            return await res.json();
        } catch (e) {
            console.error("Fetch Order History Error:", e);
            return null;
        }
    },

    async placeOrder(orderData: any) {
        try {
            const token = localStorage.getItem("dineiq_access_token");

            const res = await fetch(`${API_BASE_URL}/place-order`, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    ...(token ? { Authorization: `Bearer ${token}` } : {}),
                },
                body: JSON.stringify(orderData),
            });

            return await res.json();
        } catch (e) {
            console.error("Place Order Error:", e);
            return null;
        }
    },

    async submitReview(reviewData: any, authToken: string | null) {
        try {
            const res = await fetch(`${API_BASE_URL}/reviews/submit`, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    ...(authToken ? { Authorization: `Bearer ${authToken}` } : {}),
                },
                body: JSON.stringify(reviewData),
            });
            return await res.json();
        } catch (e) {
            console.error("Submit Review Error:", e);
            return null;
        }
    },

    async fetchLatestReview(email: string, authToken: string | null) {
        try {
            const res = await fetch(`${API_BASE_URL}/reviews/customer/${email}`, {
                headers: {
                    ...(authToken ? { Authorization: `Bearer ${authToken}` } : {}),
                },
            });
            return await res.json();
        } catch (e) {
            console.error("Fetch Latest Review Error:", e);
            return null;
        }
    },

    async callWaiter(tableNumber: number | string, customerName: string) {
        try {
            const res = await fetch(`${API_BASE_URL}/call-waiter`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ table_number: tableNumber, customer_name: customerName }),
            });
            return await res.json();
        } catch (e) {
            console.error("Call Waiter Error:", e);
            return null;
        }
    },

    async fetchActiveOrder(tableNumber: number | string) {
        try {
            const token = localStorage.getItem("dineiq_access_token");

            const res = await fetch(`${API_BASE_URL}/active-order/${tableNumber}`, {
                headers: {
                    ...(token ? { Authorization: `Bearer ${token}` } : {}),
                },
            });

            return await res.json();
        } catch (e) {
            console.error("Fetch Active Order Error:", e);
            return null;
        }
    },

    async fetchFavorites(authToken: string) {
        const res = await fetch(`${API_BASE_URL}/favorites`, {
            headers: {
                Authorization: `Bearer ${authToken}`,
            },
        });

        if (!res.ok) {
            throw new Error("Failed to fetch favourites");
        }

        return await res.json();
    },

    async addFavorite(itemId: string, authToken: string) {
        const res = await fetch(`${API_BASE_URL}/favorites/${encodeURIComponent(itemId)}`, {
            method: "POST",
            headers: {
                Authorization: `Bearer ${authToken}`,
            },
        });

        if (!res.ok) {
            throw new Error("Failed to add favourite");
        }

        return await res.json();
    },

    async removeFavorite(itemId: string, authToken: string) {
        const res = await fetch(`${API_BASE_URL}/favorites/${encodeURIComponent(itemId)}`, {
            method: "DELETE",
            headers: {
                Authorization: `Bearer ${authToken}`,
            },
        });

        if (!res.ok) {
            throw new Error("Failed to remove favourite");
        }

        return await res.json();
    },
};