
import { useNavigate } from "react-router-dom";
import { ArrowLeft, Heart, ShoppingCart, Trash2, UtensilsCrossed } from "lucide-react";
import { useFavorites } from "@/contexts/FavoritesContext";
import { useCart } from "@/contexts/CartContext";
import { useUser } from "@/contexts/UserContext";
import { Button } from "@/components/ui/button";
import type { MenuItem } from "@/lib/data";

const PageStyle = () => (
    <style>{`
    @import url('https://fonts.googleapis.com/css2?family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700;9..40,800&display=swap');
    .favorites-page { font-family: 'DM Sans', sans-serif !important; }
    .favorites-page * { font-family: 'DM Sans', sans-serif !important; }
  `}</style>
);

export default function FavoritesPage() {
    const navigate = useNavigate();
    const { favorites, loading, removeFavorite } = useFavorites();
    const { addItem, getItemQuantity } = useCart();
    const { fullMenu } = useUser();

    const handleAddToCart = (itemId: string) => {
        const menuItem = fullMenu.find((item) => item.id === itemId);

        if (!menuItem) {
            console.error("Menu item not found:", itemId);
            return;
        }

        addItem(menuItem, false, "Favourites");
    };

    return (
        <div className="min-h-screen bg-[#F8F8F8] favorites-page">
            <PageStyle />

            <header
                className="sticky top-0 z-30"
                style={{
                    background: "linear-gradient(135deg, #1A1A1A 0%, #2C1A0E 100%)",
                    padding: "48px 16px 20px",
                }}
            >
                <div className="flex items-center gap-3">
                    <button
                        onClick={() => navigate("/home")}
                        className="w-9 h-9 rounded-xl flex items-center justify-center"
                        style={{
                            background: "rgba(255,255,255,0.12)",
                            border: "1px solid rgba(255,255,255,0.2)",
                        }}
                    >
                        <ArrowLeft className="w-5 h-5 text-white" />
                    </button>

                    <div>
                        <h1 className="text-lg font-extrabold text-white">
                            My Favourites
                        </h1>
                        <p className="text-xs text-white/60">
                            Your saved dishes, all in one place
                        </p>
                    </div>

                    <div className="ml-auto">
                        <Heart className="w-6 h-6 text-red-400 fill-red-400" />
                    </div>
                </div>
            </header>

            <main className="max-w-2xl mx-auto px-4 py-5">
                <div className="flex items-center justify-between mb-5">
                    <h2 className="font-bold text-gray-800">Saved Dishes</h2>
                    <span className="text-xs font-semibold text-gray-500">
                        {favorites.length} {favorites.length === 1 ? "dish" : "dishes"}
                    </span>
                </div>

                {loading ? (
                    <div className="py-16 text-center text-gray-500">
                        Loading your favourites...
                    </div>
                ) : favorites.length === 0 ? (
                    <div className="bg-white rounded-2xl border border-gray-100 py-14 px-6 text-center">
                        <div className="w-16 h-16 rounded-full bg-red-50 flex items-center justify-center mx-auto mb-4">
                            <Heart className="w-8 h-8 text-red-400" />
                        </div>
                        <h3 className="text-lg font-bold text-gray-800">
                            No favourites yet
                        </h3>
                        <p className="text-sm text-gray-500 mt-2 mb-6">
                            Tap the heart on any dish to save it here.
                        </p>
                        <Button
                            onClick={() => navigate("/home")}
                            className="rounded-xl bg-[#2C1A0E] hover:bg-[#3B2415]"
                        >
                            Explore Menu
                        </Button>
                    </div>
                ) : (
                    <div className="space-y-3">
                        {favorites.map((favorite) => {
                            const menuItem = fullMenu.find(
                                (item) => item.id === favorite.item_id
                            );

                            const displayItem: MenuItem = menuItem || {
                                id: favorite.item_id,
                                name: favorite.name,
                                description: favorite.description || "",
                                price: favorite.current_price,
                                originalPrice: favorite.base_price,
                                rating: 0,
                                ratingCount: 0,
                                image: "",
                                isVeg: true,
                                category: favorite.category || "Menu",
                            };

                            const quantity = getItemQuantity(favorite.item_id);

                            return (
                                <div
                                    key={favorite.item_id}
                                    className="bg-white rounded-2xl border border-gray-100 p-3 flex gap-3 shadow-sm"
                                >
                                    <div className="w-24 h-24 rounded-xl bg-gray-100 overflow-hidden shrink-0">
                                        {displayItem.image ? (
                                            <img
                                                src={displayItem.image}
                                                alt={displayItem.name}
                                                className="w-full h-full object-cover"
                                            />
                                        ) : (
                                            <div className="w-full h-full flex items-center justify-center">
                                                <UtensilsCrossed className="w-7 h-7 text-gray-300" />
                                            </div>
                                        )}
                                    </div>

                                    <div className="flex-1 min-w-0 py-1">
                                        <div className="flex items-start justify-between gap-2">
                                            <div className="min-w-0">
                                                <h3 className="font-bold text-sm text-gray-800 truncate">
                                                    {favorite.name}
                                                </h3>
                                                <p className="text-xs text-gray-500 mt-1">
                                                    {favorite.category}
                                                </p>
                                            </div>

                                            <button
                                                onClick={() => void removeFavorite(favorite.item_id)}
                                                className="p-2 rounded-full bg-red-50 text-red-500 shrink-0"
                                                aria-label={`Remove ${favorite.name} from favourites`}
                                            >
                                                <Trash2 className="w-4 h-4" />
                                            </button>
                                        </div>

                                        <p className="font-extrabold text-gray-900 mt-2">
                                            ₹{favorite.current_price}
                                        </p>

                                        <button
                                            onClick={() => handleAddToCart(favorite.item_id)}
                                            className="mt-2 inline-flex items-center gap-1.5 text-xs font-bold text-white bg-[#2C1A0E] px-3 py-2 rounded-lg active:scale-95 transition-transform"
                                        >
                                            <ShoppingCart className="w-3.5 h-3.5" />
                                            {quantity > 0 ? `Add More (${quantity} in cart)` : "Add to Cart"}
                                        </button>
                                    </div>
                                </div>
                            );
                        })}
                    </div>
                )}
            </main>
        </div>
    );
}

