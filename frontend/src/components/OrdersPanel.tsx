"use client";

import { useCallback, useEffect, useState } from "react";
import { PackageCheck, RefreshCw, XCircle } from "lucide-react";
import { api, ApiError } from "@/lib/api";
import type { OrderResponse } from "@/lib/types";

const STEPS = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"] as const;

interface OrdersPanelProps {
  token: string;
  refreshTrigger: number;
}

export function OrdersPanel({ token, refreshTrigger }: OrdersPanelProps) {
  const [orders, setOrders] = useState<OrderResponse[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadOrders = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await api.listOrders(token);
      setOrders(res.orders);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to load orders.");
    } finally {
      setLoading(false);
    }
  }, [token]);

  useEffect(() => {
    loadOrders();
  }, [loadOrders, refreshTrigger]);

  // Auto-poll every 5s while any order is still progressing
  useEffect(() => {
    const hasActive = orders.some(
      (o) => o.status !== "DELIVERED" && o.status !== "CANCELLED"
    );
    if (!hasActive) return;
    const timer = setInterval(loadOrders, 5000);
    return () => clearInterval(timer);
  }, [orders, loadOrders]);

  const handleCancel = async (orderId: string) => {
    setError(null);
    try {
      const updated = await api.cancelOrder(token, orderId);
      setOrders((prev) => prev.map((o) => (o.order_id === orderId ? updated : o)));
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not cancel order.");
    }
  };

  return (
    <section className="bg-white rounded-2xl border border-slate-200 shadow-sm p-4 sm:p-5 space-y-4 min-h-[calc(100vh-7.5rem)]">
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-base font-bold text-slate-900">Your Orders</h2>
          <p className="text-xs text-slate-500">
            Live order lifecycle advances automatically every 15s (auto-refreshes).
          </p>
        </div>
        <button
          type="button"
          onClick={loadOrders}
          disabled={loading}
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-3 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-50"
        >
          <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} /> Refresh
        </button>
      </div>

      {error && (
        <div className="rounded-lg bg-red-50 border border-red-200 px-3 py-2 text-xs text-red-700">
          {error}
        </div>
      )}

      {orders.length === 0 ? (
        <div className="py-16 text-center text-sm text-slate-400">
          <PackageCheck className="w-8 h-8 mx-auto mb-2 text-slate-300" />
          No orders yet.
        </div>
      ) : (
        <div className="space-y-4">
          {orders.map((order) => {
            const stepIdx = STEPS.indexOf(order.status as (typeof STEPS)[number]);
            const cancelled = order.status === "CANCELLED";

            return (
              <div key={order.order_id} className="rounded-xl border border-slate-200 p-4 space-y-3">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div>
                    <div className="font-semibold text-sm text-slate-900">
                      {order.restaurant.name}{" "}
                      <span className="font-normal text-slate-400">({order.restaurant.id})</span>
                    </div>
                    <div className="text-[11px] font-mono text-slate-400 mt-0.5">
                      {order.order_id}
                    </div>
                  </div>
                  <div className="text-right">
                    <span
                      className={`inline-block px-2.5 py-0.5 rounded-full text-xs font-semibold ${
                        cancelled
                          ? "bg-red-100 text-red-700"
                          : order.status === "DELIVERED"
                          ? "bg-emerald-100 text-emerald-700"
                          : "bg-orange-100 text-orange-800"
                      }`}
                    >
                      {order.status.replace(/_/g, " ")}
                    </span>
                    <div className="text-sm font-bold text-slate-900 mt-1">₹{order.total}</div>
                  </div>
                </div>

                {!cancelled ? (
                  <div className="grid grid-cols-5 gap-1 pt-1">
                    {STEPS.map((step, i) => {
                      const done = i <= stepIdx;
                      return (
                        <div key={step} className="space-y-1">
                          <div
                            className={`h-1.5 rounded-full ${
                              done ? "bg-brand-500" : "bg-slate-200"
                            }`}
                          />
                          <div
                            className={`text-[9px] sm:text-[10px] font-medium truncate ${
                              done ? "text-brand-700" : "text-slate-400"
                            }`}
                          >
                            {step.replace(/_/g, " ")}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <div className="inline-flex items-center gap-1.5 text-xs text-red-600">
                    <XCircle className="w-4 h-4" /> Order cancelled
                  </div>
                )}

                <div className="text-xs text-slate-600 space-y-0.5 border-t border-slate-100 pt-2">
                  {order.items.map((it) => (
                    <div key={it.dish_id} className="flex justify-between">
                      <span>
                        {it.quantity}× {it.name}{" "}
                        <span className="font-mono text-[10px] text-slate-400">({it.dish_id})</span>
                      </span>
                      <span>₹{it.line_total}</span>
                    </div>
                  ))}
                  <div className="text-[11px] text-slate-400 pt-1">
                    Deliver to: {order.delivery_address.address} · ETA {order.eta_minutes} min
                  </div>
                </div>

                {order.can_cancel && (
                  <button
                    type="button"
                    onClick={() => handleCancel(order.order_id)}
                    className="rounded-lg border border-red-200 bg-red-50 hover:bg-red-100 text-red-700 text-xs font-semibold px-3 py-1.5 transition"
                  >
                    Cancel order
                  </button>
                )}
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
