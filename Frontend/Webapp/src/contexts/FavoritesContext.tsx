
import React, {
    createContext,
    useCallback,
    useContext,
    useEffect,
    useState,
    ReactNode,
} from "react";
import { useUser } from "./UserContext";
import { api } from "@/api";

interface FavoriteItem {
    item_id: string;
    name: string;
    category: string;
    description: string;
    current_price: number;
    base_price: number;
    created_at: string;
}

interface FavoritesContextType {
    favorites: FavoriteItem[];
    favoriteIds: Set<string>;
    loading: boolean;
    isFavorite: (itemId: string) => boolean;
    addFavorite: (itemId: string) => Promise<void>;
    removeFavorite: (itemId: string) => Promise<void>;
    toggleFavorite: (itemId: string) => Promise<void>;
    refreshFavorites: () => Promise<void>;
}

const FavoritesContext = createContext<FavoritesContextType | undefined>(
    undefined
);

export default function FavoritesProvider({
    children,
}: {
    children: ReactNode;
}) {
    const { authToken, isLoggedIn } = useUser();

    const [favorites, setFavorites] = useState<FavoriteItem[]>([]);
    const [loading, setLoading] = useState(false);

    const refreshFavorites = useCallback(async () => {
        if (!isLoggedIn || !authToken) {
            setFavorites([]);
            return;
        }

        setLoading(true);

        try {
            const response = await api.fetchFavorites(authToken);
            setFavorites(response.favorites || []);
        } catch (error) {
            console.error("Fetch Favorites Error:", error);
        } finally {
            setLoading(false);
        }
    }, [authToken, isLoggedIn]);

    useEffect(() => {
        if (isLoggedIn && authToken) {
            void refreshFavorites();
        } else {
            setFavorites([]);
            setLoading(false);
        }
    }, [isLoggedIn, authToken, refreshFavorites]);

    const addFavorite = async (itemId: string) => {
        if (!authToken || !isLoggedIn) {
            throw new Error("Please log in to save favourites.");
        }

        await api.addFavorite(itemId, authToken);
        await refreshFavorites();
    };

    const removeFavorite = async (itemId: string) => {
        if (!authToken || !isLoggedIn) {
            throw new Error("Please log in to manage favourites.");
        }

        await api.removeFavorite(itemId, authToken);
        await refreshFavorites();
    };

    const isFavorite = (itemId: string) =>
        favorites.some((item) => item.item_id === itemId);

    const toggleFavorite = async (itemId: string) => {
        if (isFavorite(itemId)) {
            await removeFavorite(itemId);
        } else {
            await addFavorite(itemId);
        }
    };

    const favoriteIds = new Set(favorites.map((item) => item.item_id));

    return (
        <FavoritesContext.Provider
            value={{
                favorites,
                favoriteIds,
                loading,
                isFavorite,
                addFavorite,
                removeFavorite,
                toggleFavorite,
                refreshFavorites,
            }}
        >
            {children}
        </FavoritesContext.Provider>
    );
}

export function useFavorites() {
    const context = useContext(FavoritesContext);

    if (!context) {
        throw new Error("useFavorites must be used within a FavoritesProvider");
    }

    return context;
}
