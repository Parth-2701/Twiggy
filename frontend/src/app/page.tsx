"use client";

import { useCallback, useEffect, useState } from "react";
import {
  Compass,
  LogOut,
  PackageCheck,
  Sparkles,
  User as UserIcon,
} from "lucide-react";
import { AuthView } from "@/components/AuthView";
import { CartPanel } from "@/components/CartPanel";
import { ChatPanel } from "@/components/ChatPanel";
import { ExplorePanel } from "@/components/ExplorePanel";
import { OrdersPanel } from "@/components/OrdersPanel";
import { ProfilePanel } from "@/components/ProfilePanel";
import { api } from "@/lib/api";
import type { CartResponse, UserProfile } from "@/lib/types";

type Tab = "chat" | "explore" | "orders" | "profile";

const TOKEN_STORAGE_KEY = "twiggy_genie_token";

export default function HomePage() {
  const [token, setToken] = useState<string | null>(null);
  const [user, setUser] = useState<UserProfile | null>(null);
  const [cart, setCart] = useState<CartResponse | null>(null);
  const [tab, setTab] = useState<Tab>("chat");
  const [ordersRefresh, setOrdersRefresh] = useState(0);
  const [activeOrderId, setActiveOrderId] = useState<string | null>(null);
  const [bootstrapping, setBootstrapping] = useState(true);

  const handleOrderActivity = useCallback((orderId?: string) => {
    setOrdersRefresh((n) => n + 1);
    if (orderId) {
      setActiveOrderId(orderId);
    }
  }, []);

  const loadSessionData = useCallback(async (authToken: string) => {
    const [profile, activeCart] = await Promise.all([
      api.getProfile(authToken),
      api.getCart(authToken),
    ]);
    setUser(profile);
    setCart(activeCart);
  }, []);

  useEffect(() => {
    const saved = window.localStorage.getItem(TOKEN_STORAGE_KEY);
    if (!saved) {
      setBootstrapping(false);
      return;
    }
    loadSessionData(saved)
      .then(() => setToken(saved))
      .catch(() => {
        window.localStorage.removeItem(TOKEN_STORAGE_KEY);
      })
      .finally(() => setBootstrapping(false));
  }, [loadSessionData]);

  const handleAuthenticated = async (newToken: string, newUser: UserProfile) => {
    window.localStorage.setItem(TOKEN_STORAGE_KEY, newToken);
    setToken(newToken);
    setUser(newUser);
    try {
      setCart(await api.getCart(newToken));
    } catch {
      setCart(null);
    }
  };

  const handleLogout = () => {
    window.localStorage.removeItem(TOKEN_STORAGE_KEY);
    setToken(null);
    setUser(null);
    setCart(null);
    setActiveOrderId(null);
    setTab("chat");
  };

  const handleProfileUpdated = async (updated: UserProfile) => {
    setUser(updated);
    if (token) {
      setCart(await api.getCart(token));
    }
  };

  if (bootstrapping) {
    return (
      <div className="min-h-screen flex items-center justify-center text-sm text-slate-500">
        Loading Twiggy Genie...
      </div>
    );
  }

  if (!token || !user) {
    return <AuthView onAuthenticated={handleAuthenticated} />;
  }

  const navItems: { id: Tab; label: string; icon: React.ReactNode }[] = [
    { id: "chat", label: "Genie", icon: <Sparkles className="w-4 h-4" /> },
    { id: "explore", label: "Explore", icon: <Compass className="w-4 h-4" /> },
    { id: "orders", label: "Orders", icon: <PackageCheck className="w-4 h-4" /> },
    { id: "profile", label: "Profile", icon: <UserIcon className="w-4 h-4" /> },
  ];

  return (
    <div className="min-h-screen flex flex-col">
      <header className="sticky top-0 z-20 bg-white border-b border-slate-200 px-4 py-2.5">
        <div className="max-w-7xl mx-auto flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <div className="w-8 h-8 rounded-lg bg-brand-500 text-white flex items-center justify-center">
              <Sparkles className="w-4 h-4" />
            </div>
            <div>
              <div className="text-sm font-bold text-slate-900 leading-tight">Twiggy Genie</div>
              <div className="text-[11px] text-slate-500">
                {user.city} · {user.diet}
                {user.allergens.length > 0 && ` · no ${user.allergens.join(", ")}`}
              </div>
            </div>
          </div>

          <nav className="flex items-center gap-1 bg-slate-100 rounded-xl p-1">
            {navItems.map((item) => (
              <button
                key={item.id}
                type="button"
                onClick={() => setTab(item.id)}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition ${
                  tab === item.id
                    ? "bg-white text-slate-900 shadow-sm"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                {item.icon}
                {item.label}
              </button>
            ))}
          </nav>

          <button
            type="button"
            onClick={handleLogout}
            className="inline-flex items-center gap-1.5 text-xs font-medium text-slate-500 hover:text-red-600 transition"
          >
            <LogOut className="w-3.5 h-3.5" /> Sign out
          </button>
        </div>
      </header>

      <main className="flex-1 max-w-7xl w-full mx-auto p-4 grid grid-cols-1 lg:grid-cols-12 gap-4">
        <div className="lg:col-span-8">
          <div className={tab === "chat" ? "block" : "hidden"}>
            <ChatPanel
              key={user.user_id}
              token={token}
              userId={user.user_id}
              city={user.city}
              activeOrderId={activeOrderId}
              onCartUpdate={setCart}
              onOrderActivity={handleOrderActivity}
            />
          </div>
          {tab === "explore" && (
            <ExplorePanel token={token} city={user.city} onCartUpdate={setCart} />
          )}
          {tab === "orders" && <OrdersPanel token={token} refreshTrigger={ordersRefresh} />}
          {tab === "profile" && (
            <ProfilePanel token={token} user={user} onUpdated={handleProfileUpdated} />
          )}
        </div>

        <div className="lg:col-span-4">
          <CartPanel
            token={token}
            cart={cart}
            onCartChange={setCart}
            onOrderPlaced={(order) => {
              handleOrderActivity(order.order_id);
            }}
          />
        </div>
      </main>
    </div>
  );
}
