"use client";

import { useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  Minus,
  Plus,
  ShoppingBag,
  Trash2,
} from "lucide-react";
import { api, ApiError } from "@/lib/api";
import type { CartResponse, OrderResponse, PreviewOrderResponse } from "@/lib/types";

interface CartPanelProps {
  token: string;
  cart: CartResponse | null;
  onCartChange: (cart: CartResponse) => void;
  onOrderPlaced: (order: OrderResponse) => void;
}

export function CartPanel({ token, cart, onCartChange, onOrderPlaced }: CartPanelProps) {
  const [preview, setPreview] = useState<PreviewOrderResponse | null>(null);
  const [highValueStep, setHighValueStep] = useState<"idle" | "warned" | "acknowledged">("idle");
  const [budgetStep, setBudgetStep] = useState<"idle" | "warned" | "confirmed">("idle");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [successOrder, setSuccessOrder] = useState<OrderResponse | null>(null);

  const resetPreview = () => {
    setPreview(null);
    setHighValueStep("idle");
    setBudgetStep("idle");
  };

  const handleQty = async (dishId: string, nextQty: number) => {
    setError(null);
    setSuccessOrder(null);
    resetPreview();
    setBusy(true);
    try {
      const updated =
        nextQty <= 0
          ? await api.removeFromCart(token, dishId)
          : await api.updateCartItem(token, dishId, nextQty);
      onCartChange(updated);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to update cart.");
    } finally {
      setBusy(false);
    }
  };

  const handleClear = async () => {
    setError(null);
    resetPreview();
    setBusy(true);
    try {
      const updated = await api.clearCart(token);
      onCartChange(updated);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to clear cart.");
    } finally {
      setBusy(false);
    }
  };

  const handlePreview = async () => {
    setError(null);
    setSuccessOrder(null);
    setBusy(true);
    try {
      const p = await api.previewOrder(token);
      setPreview(p);
      setHighValueStep(p.requires_high_value_ack ? "warned" : "idle");
      setBudgetStep(p.exceeds_profile_budget ? "warned" : "idle");
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to preview order.");
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmPlace = async () => {
    if (!preview) return;
    setError(null);
    setBusy(true);
    try {
      // First click on a high-value (>₹2,000) or over-default-budget preview records
      // acknowledgement / confirmation ONLY — never places the order in one click.
      const needsHvConfirm = preview.requires_high_value_ack && highValueStep === "warned";
      const needsBudgetConfirm = Boolean(preview.exceeds_profile_budget) && budgetStep === "warned";
      if (needsHvConfirm || needsBudgetConfirm) {
        if (needsHvConfirm) {
          await api.acknowledgeHighValue(token, preview.confirmation_id);
          setHighValueStep("acknowledged");
        }
        if (needsBudgetConfirm) {
          setBudgetStep("confirmed");
        }
        return;
      }
      const placed = await api.placeOrder(token, preview.confirmation_id);
      setSuccessOrder(placed);
      resetPreview();
      const emptyCart = await api.getCart(token);
      onCartChange(emptyCart);
      onOrderPlaced(placed);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not place order.");
    } finally {
      setBusy(false);
    }
  };

  const items = cart?.items || [];

  return (
    <aside className="bg-white rounded-2xl border border-slate-200 shadow-sm flex flex-col h-full max-h-[calc(100vh-7.5rem)]">
      <div className="px-4 py-3 border-b border-slate-100 flex items-center justify-between">
        <div className="flex items-center gap-2">
          <ShoppingBag className="w-4 h-4 text-brand-600" />
          <h2 className="font-semibold text-sm text-slate-900">Live Cart</h2>
          {cart && cart.item_count > 0 && (
            <span className="px-1.5 py-0.5 rounded-full bg-brand-100 text-brand-700 text-[11px] font-semibold">
              {cart.item_count}
            </span>
          )}
        </div>
        {items.length > 0 && (
          <button
            type="button"
            disabled={busy}
            onClick={handleClear}
            className="text-xs text-slate-400 hover:text-red-600 transition"
          >
            Clear
          </button>
        )}
      </div>

      <div className="flex-1 overflow-y-auto p-4 space-y-3">
        {cart?.restaurant && items.length > 0 && (
          <div className="rounded-lg bg-slate-50 border border-slate-200 px-3 py-2 text-xs">
            <div className="font-semibold text-slate-900">
              {cart.restaurant.name}{" "}
              <span className="font-normal text-slate-500">({cart.restaurant.id})</span>
            </div>
            <div className="text-slate-500 flex items-center gap-2 mt-0.5">
              <span>{cart.restaurant.cuisine}</span>
              {cart.eta_minutes !== null && (
                <span className="inline-flex items-center gap-1 text-emerald-700 font-medium">
                  <Clock className="w-3 h-3" /> {cart.eta_minutes} min
                </span>
              )}
            </div>
          </div>
        )}

        {cart?.policy_warnings && cart.policy_warnings.length > 0 && (
          <div className="rounded-lg bg-red-50 border border-red-200 p-2.5 text-xs text-red-700 space-y-1">
            {cart.policy_warnings.map((w, i) => (
              <div key={i} className="flex items-start gap-1.5">
                <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" />
                <span>{w}</span>
              </div>
            ))}
          </div>
        )}

        {items.length === 0 ? (
          <div className="text-center py-10 text-sm text-slate-400">
            Your cart is empty.
            <p className="text-xs mt-1">Ask Genie or add items from Explore.</p>
          </div>
        ) : (
          <div className="space-y-2.5">
            {items.map((item) => (
              <div
                key={item.dish_id}
                className="rounded-lg border border-slate-200 p-2.5 flex items-start justify-between gap-2"
              >
                <div className="min-w-0">
                  <div className="text-sm font-medium text-slate-900 leading-snug">
                    {item.name}
                  </div>
                  <div className="flex flex-wrap items-center gap-1 mt-1">
                    <span className="text-[10px] font-mono text-slate-400">{item.dish_id}</span>
                    <span
                      className={`text-[10px] px-1.5 py-0.2 rounded font-medium ${
                        item.veg_type === "veg"
                          ? "bg-emerald-50 text-emerald-700"
                          : item.veg_type === "egg"
                          ? "bg-amber-50 text-amber-700"
                          : "bg-red-50 text-red-700"
                      }`}
                    >
                      {item.veg_type}
                    </span>
                    {item.jain_friendly && (
                      <span className="text-[10px] px-1.5 py-0.2 rounded bg-teal-50 text-teal-700 font-medium">
                        Jain
                      </span>
                    )}
                  </div>
                  <div className="text-xs text-slate-500 mt-1">
                    ₹{item.unit_price} × {item.quantity} ={" "}
                    <span className="font-semibold text-slate-800">₹{item.line_total}</span>
                  </div>
                </div>
                <div className="flex items-center gap-1 shrink-0">
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => handleQty(item.dish_id, item.quantity - 1)}
                    aria-label="Decrease quantity"
                    className="w-6 h-6 rounded border border-slate-200 flex items-center justify-center hover:bg-slate-100"
                  >
                    {item.quantity === 1 ? (
                      <Trash2 className="w-3 h-3 text-red-500" />
                    ) : (
                      <Minus className="w-3 h-3" />
                    )}
                  </button>
                  <span className="w-5 text-center text-xs font-semibold">{item.quantity}</span>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => handleQty(item.dish_id, item.quantity + 1)}
                    aria-label="Increase quantity"
                    className="w-6 h-6 rounded border border-slate-200 flex items-center justify-center hover:bg-slate-100"
                  >
                    <Plus className="w-3 h-3" />
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}

        {cart?.exceeds_high_value_threshold && items.length > 0 && (
          <div className="rounded-lg bg-amber-50 border border-amber-300 p-2.5 text-xs text-amber-900 flex items-start gap-2">
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5 text-amber-600" />
            <span>
              Total exceeds ₹{cart.high_value_threshold}. Extra confirmation is required before
              placing this order.
            </span>
          </div>
        )}

        {preview && (
          <div className="rounded-xl border-2 border-brand-500/40 bg-orange-50/60 p-3 space-y-2 text-xs">
            <div className="font-semibold text-slate-900 flex items-center justify-between">
              <span>Order Preview Ready</span>
              <span className="text-brand-700">₹{preview.total}</span>
            </div>
            <div className="font-mono text-[10px] text-slate-600 break-all">
              ID: {preview.confirmation_id}
            </div>
            <div className="text-slate-600">
              Deliver to: {preview.delivery_address.address} ({preview.eta_minutes} min)
            </div>
            {preview.profile_budget_warning && (
              <div className="rounded bg-amber-50 border border-amber-200 text-amber-900 p-2 font-medium">
                {preview.profile_budget_warning}
              </div>
            )}
            {preview.high_value_warning && (
              <div className="rounded bg-amber-100 text-amber-900 p-2 font-medium">
                {preview.high_value_warning}
              </div>
            )}
            {(highValueStep === "warned" || budgetStep === "warned") && (
              <div className="text-[11px] text-amber-900 font-medium">
                Step 1 of 2: Review the warning above before confirming placement.
              </div>
            )}
            {(highValueStep === "acknowledged" || budgetStep === "confirmed") && (
              <div className="text-[11px] text-emerald-800 font-medium">
                Step 2 of 2: Double-check complete — click below to place ₹{preview.total}.
              </div>
            )}
            <div className="flex gap-2 pt-1">
              <button
                type="button"
                disabled={busy}
                onClick={handleConfirmPlace}
                className="flex-1 rounded-lg bg-brand-600 hover:bg-brand-700 disabled:opacity-60 text-white font-semibold py-2 transition"
              >
                {highValueStep === "warned"
                  ? `Continue (above ₹${preview.high_value_threshold})`
                  : budgetStep === "warned"
                  ? `Continue (above ₹${preview.profile_budget})`
                  : highValueStep === "acknowledged" || budgetStep === "confirmed"
                  ? `Yes, place ₹${preview.total} order`
                  : `Place order (₹${preview.total})`}
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={resetPreview}
                className="px-3 rounded-lg border border-slate-300 bg-white text-slate-600 hover:bg-slate-50"
              >
                Cancel
              </button>
            </div>
          </div>
        )}

        {successOrder && (
          <div className="rounded-lg bg-emerald-50 border border-emerald-200 p-2.5 text-xs text-emerald-800 flex items-start gap-2">
            <CheckCircle2 className="w-4 h-4 shrink-0 mt-0.5 text-emerald-600" />
            <div>
              <div className="font-semibold">Order placed! ({successOrder.status})</div>
              <div className="font-mono text-[10px] mt-0.5 break-all">
                {successOrder.order_id}
              </div>
            </div>
          </div>
        )}

        {error && (
          <div className="rounded-lg bg-red-50 border border-red-200 p-2.5 text-xs text-red-700">
            {error}
          </div>
        )}
      </div>

      {items.length > 0 && (
        <div className="border-t border-slate-100 p-4 space-y-2.5 bg-slate-50/60 rounded-b-2xl">
          <div className="flex items-center justify-between text-sm">
            <span className="text-slate-600">Total</span>
            <span className="font-bold text-slate-900">₹{cart?.total ?? 0}</span>
          </div>
          {!preview && (
            <button
              type="button"
              disabled={busy}
              onClick={handlePreview}
              className="w-full rounded-lg bg-slate-900 hover:bg-slate-800 disabled:opacity-60 text-white font-semibold py-2 text-sm transition"
            >
              {busy ? "Working..." : "Preview Order"}
            </button>
          )}
        </div>
      )}
    </aside>
  );
}
