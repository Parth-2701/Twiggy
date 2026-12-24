"use client";

import { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  Clock,
  Flame,
  Plus,
  Search,
  Star,
} from "lucide-react";
import { api, ApiError } from "@/lib/api";
import type { CartResponse, MenuResponse, RestaurantSummary } from "@/lib/types";

interface ExplorePanelProps {
  token: string;
  city: string;
  onCartUpdate: (cart: CartResponse) => void;
}

export function ExplorePanel({ token, city, onCartUpdate }: ExplorePanelProps) {
  const [restaurants, setRestaurants] = useState<RestaurantSummary[]>([]);
  const [loading, setLoading] = useState(false);
  const [query, setQuery] = useState("");
  const [cuisine, setCuisine] = useState("");
  const [maxPrice, setMaxPrice] = useState("");
  const [maxEta, setMaxEta] = useState("");
  const [jainOnly, setJainOnly] = useState(false);
  const [includeClosed, setIncludeClosed] = useState(false);
  const [selected, setSelected] = useState<MenuResponse | null>(null);
  const [safeOnly, setSafeOnly] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [toast, setToast] = useState<string | null>(null);

  const loadRestaurants = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await api.searchRestaurants(token, {
        query,
        cuisine,
        jain_only: jainOnly,
        max_price: maxPrice,
        max_eta: maxEta,
        include_closed: includeClosed,
      });
      setRestaurants(res.restaurants);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to load restaurants.");
    } finally {
      setLoading(false);
    }
  }, [token, query, cuisine, jainOnly, maxPrice, maxEta, includeClosed]);

  useEffect(() => {
    loadRestaurants();
  }, [loadRestaurants]);

  const openMenu = async (restaurantId: string, nextSafe = safeOnly) => {
    setLoading(true);
    setError(null);
    try {
      const menu = await api.getMenu(token, restaurantId, nextSafe, jainOnly);
      setSelected(menu);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to load menu.");
    } finally {
      setLoading(false);
    }
  };

  const handleAdd = async (dishId: string, dishName: string) => {
    setError(null);
    setToast(null);
    try {
      const cart = await api.addToCart(token, dishId, 1, jainOnly);
      onCartUpdate(cart);
      setToast(`Added ${dishName} (${dishId})`);
      setTimeout(() => setToast(null), 2500);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not add dish.");
    }
  };

  return (
    <section className="bg-white rounded-2xl border border-slate-200 shadow-sm p-4 sm:p-5 space-y-4 min-h-[calc(100vh-7.5rem)]">
      {toast && (
        <div className="rounded-lg bg-emerald-50 border border-emerald-200 px-3 py-2 text-xs text-emerald-800 font-medium">
          {toast}
        </div>
      )}
      {error && (
        <div className="rounded-lg bg-red-50 border border-red-200 px-3 py-2 text-xs text-red-700">
          {error}
        </div>
      )}

      {selected ? (
        <div className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <button
              type="button"
              onClick={() => setSelected(null)}
              className="inline-flex items-center gap-1.5 text-xs font-medium text-slate-600 hover:text-slate-900"
            >
              <ArrowLeft className="w-3.5 h-3.5" /> Back to restaurants
            </button>
            <label className="inline-flex items-center gap-1.5 text-xs text-slate-600 cursor-pointer">
              <input
                type="checkbox"
                checked={safeOnly}
                onChange={(e) => {
                  const next = e.target.checked;
                  setSafeOnly(next);
                  openMenu(selected.restaurant.id, next);
                }}
              />
              Hide unsafe dishes ({selected.blocked_by_profile_count} blocked)
            </label>
          </div>

          <div className="rounded-xl bg-slate-50 border border-slate-200 p-4 flex flex-wrap items-center justify-between gap-3">
            <div>
              <div className="flex items-center gap-2">
                <h2 className="text-lg font-bold text-slate-900">{selected.restaurant.name}</h2>
                <span className="text-xs font-mono text-slate-400">{selected.restaurant.id}</span>
                {!selected.restaurant.is_open && (
                  <span className="px-2 py-0.5 rounded-full bg-red-100 text-red-700 text-[11px] font-semibold">
                    Closed
                  </span>
                )}
              </div>
              <p className="text-xs text-slate-500 mt-0.5">
                {selected.restaurant.cuisine} · {selected.restaurant.city} · Hours:{" "}
                {selected.restaurant.open_hours} · {selected.restaurant.distance_km} km (
                {selected.restaurant.travel_minutes} min travel)
              </p>
            </div>
            <div className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-white border border-slate-200 text-xs font-semibold">
              <Star className="w-3.5 h-3.5 text-amber-500 fill-amber-500" />
              {selected.restaurant.rating.toFixed(1)}
            </div>
          </div>

          {selected.notices.length > 0 && (
            <div className="rounded-lg bg-amber-50 border border-amber-200 p-3 text-xs text-amber-900 space-y-1">
              {selected.notices.map((n, i) => (
                <div key={i} className="flex items-start gap-1.5">
                  <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
                  <span>{n}</span>
                </div>
              ))}
            </div>
          )}

          <p className="text-[11px] text-slate-400">{selected.allergen_disclaimer}</p>

          <div className="grid sm:grid-cols-2 gap-3">
            {selected.dishes.map((dish) => {
              const disabled = !dish.is_allowed || !selected.restaurant.accepting_orders;
              return (
                <div
                  key={dish.id}
                  className={`rounded-xl border p-3 flex flex-col justify-between gap-2 ${
                    disabled ? "bg-slate-50 border-slate-200 opacity-75" : "bg-white border-slate-200"
                  }`}
                >
                  <div>
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <div className="font-semibold text-sm text-slate-900">{dish.name}</div>
                        <div className="text-[11px] font-mono text-slate-400">{dish.id}</div>
                      </div>
                      <span className="font-bold text-sm text-slate-900">₹{dish.price}</span>
                    </div>

                    <div className="flex flex-wrap items-center gap-1.5 mt-2">
                      <span
                        className={`text-[10px] px-1.5 py-0.5 rounded font-medium ${
                          dish.veg_type === "veg"
                            ? "bg-emerald-50 text-emerald-700"
                            : dish.veg_type === "egg"
                            ? "bg-amber-50 text-amber-700"
                            : "bg-red-50 text-red-700"
                        }`}
                      >
                        {dish.veg_type}
                      </span>
                      {dish.jain_friendly && (
                        <span className="text-[10px] px-1.5 py-0.5 rounded bg-teal-50 text-teal-700 font-medium">
                          Jain
                        </span>
                      )}
                      <span className="text-[10px] px-1.5 py-0.5 rounded bg-orange-50 text-orange-700 inline-flex items-center gap-0.5">
                        <Flame className="w-2.5 h-2.5" /> {dish.spice_level}/5
                      </span>
                      <span className="text-[10px] px-1.5 py-0.5 rounded bg-slate-100 text-slate-600 inline-flex items-center gap-0.5">
                        <Clock className="w-2.5 h-2.5" /> {dish.eta_minutes}m
                      </span>
                    </div>

                    {dish.allergens.length > 0 && (
                      <div className="text-[11px] text-slate-500 mt-1.5">
                        Allergens: {dish.allergens.join(", ")}
                      </div>
                    )}
                    {dish.blocked_reasons.length > 0 && (
                      <div className="text-[11px] text-red-600 mt-1.5">
                        {dish.blocked_reasons.join(" • ")}
                      </div>
                    )}
                  </div>

                  <button
                    type="button"
                    disabled={disabled}
                    onClick={() => handleAdd(dish.id, dish.name)}
                    className="mt-1 inline-flex items-center justify-center gap-1 rounded-lg bg-brand-500 hover:bg-brand-600 disabled:bg-slate-200 disabled:text-slate-500 text-white text-xs font-semibold py-1.5 transition"
                  >
                    <Plus className="w-3.5 h-3.5" />
                    {!selected.restaurant.accepting_orders
                      ? "Restaurant closed"
                      : !dish.is_allowed
                      ? "Blocked by profile"
                      : "Add to cart"}
                  </button>
                </div>
              );
            })}
          </div>
        </div>
      ) : (
        <>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-base font-bold text-slate-900">Explore {city}</h2>
              <p className="text-xs text-slate-500">
                Filtered by your profile diet, allergens, and city. Raw descriptions excluded.
              </p>
            </div>
            <span className="text-xs text-slate-500">{restaurants.length} restaurants</span>
          </div>

          <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
            <div className="col-span-2 relative">
              <Search className="w-4 h-4 text-slate-400 absolute left-3 top-2.5" />
              <input
                type="text"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Search restaurant, cuisine, or dish..."
                className="w-full rounded-lg border border-slate-300 pl-9 pr-3 py-2 text-xs focus:border-brand-500 focus:outline-none"
              />
            </div>
            <input
              type="text"
              value={cuisine}
              onChange={(e) => setCuisine(e.target.value)}
              placeholder="Cuisine"
              className="rounded-lg border border-slate-300 px-3 py-2 text-xs focus:border-brand-500 focus:outline-none"
            />
            <div className="flex gap-2">
              <input
                type="number"
                min={1}
                value={maxPrice}
                onChange={(e) => setMaxPrice(e.target.value)}
                placeholder="Max ₹"
                className="w-1/2 rounded-lg border border-slate-300 px-2.5 py-2 text-xs focus:border-brand-500 focus:outline-none"
              />
              <input
                type="number"
                min={1}
                value={maxEta}
                onChange={(e) => setMaxEta(e.target.value)}
                placeholder="Max m"
                className="w-1/2 rounded-lg border border-slate-300 px-2.5 py-2 text-xs focus:border-brand-500 focus:outline-none"
              />
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-4 text-xs text-slate-600">
            <label className="inline-flex items-center gap-1.5 cursor-pointer">
              <input
                type="checkbox"
                checked={jainOnly}
                onChange={(e) => setJainOnly(e.target.checked)}
              />
              Jain-only
            </label>
            <label className="inline-flex items-center gap-1.5 cursor-pointer">
              <input
                type="checkbox"
                checked={includeClosed}
                onChange={(e) => setIncludeClosed(e.target.checked)}
              />
              Include closed restaurants
            </label>
          </div>

          {loading ? (
            <div className="py-12 text-center text-sm text-slate-400">Loading restaurants...</div>
          ) : restaurants.length === 0 ? (
            <div className="py-12 text-center text-sm text-slate-400">
              No matching restaurants found in {city} for these filters.
            </div>
          ) : (
            <div className="grid sm:grid-cols-2 gap-3">
              {restaurants.map((r) => (
                <button
                  key={r.id}
                  type="button"
                  onClick={() => openMenu(r.id)}
                  className={`text-left rounded-xl border p-3.5 transition hover:border-brand-400 hover:shadow-sm ${
                    r.is_open ? "bg-white border-slate-200" : "bg-slate-50 border-slate-200 opacity-70"
                  }`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div>
                      <div className="font-semibold text-sm text-slate-900 flex items-center gap-1.5">
                        {r.name}
                        {!r.is_open && (
                          <span className="px-1.5 py-0.5 rounded bg-red-100 text-red-700 text-[10px] font-semibold">
                            Closed
                          </span>
                        )}
                      </div>
                      <div className="text-xs text-slate-500">
                        {r.cuisine} · <span className="font-mono text-[11px]">{r.id}</span>
                      </div>
                    </div>
                    <span className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-emerald-50 text-emerald-700 text-xs font-semibold">
                      <Star className="w-3 h-3 fill-emerald-600" /> {r.rating.toFixed(1)}
                    </span>
                  </div>
                  <div className="mt-2.5 flex flex-wrap items-center gap-3 text-[11px] text-slate-500">
                    <span>{r.distance_km} km</span>
                    {r.min_eta_minutes !== null && <span>from {r.min_eta_minutes} min</span>}
                    {r.min_matching_price !== null && <span>from ₹{r.min_matching_price}</span>}
                    <span className="text-brand-700 font-medium">
                      {r.matching_dish_count} safe dishes
                    </span>
                  </div>
                </button>
              ))}
            </div>
          )}
        </>
      )}
    </section>
  );
}
