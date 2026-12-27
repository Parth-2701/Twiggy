"use client";

import { useCallback, useEffect, useState } from "react";
import { Brain, CheckCircle2, KeyRound, Shield, Trash2 } from "lucide-react";
import { api, ApiError } from "@/lib/api";
import {
  ALLERGENS,
  CITIES,
  DIETS,
  type AiSettings,
  type DietType,
  type UserMemoryItem,
  type UserProfile,
} from "@/lib/types";

interface ProfilePanelProps {
  token: string;
  user: UserProfile;
  onUpdated: (user: UserProfile) => void;
}

export function ProfilePanel({ token, user, onUpdated }: ProfilePanelProps) {
  const [name, setName] = useState(user.name);
  const [city, setCity] = useState(user.city);
  const [diet, setDiet] = useState<DietType>(user.diet);
  const [allergens, setAllergens] = useState<string[]>(user.allergens);
  const [budget, setBudget] = useState(user.budget ? String(user.budget) : "");
  const [address, setAddress] = useState(user.delivery_address?.address ?? "");
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // AI Provider Settings (BYOK) — key stays strictly in component memory, never persisted
  const [aiSettings, setAiSettings] = useState<AiSettings | null>(null);
  const [aiLoading, setAiLoading] = useState(true);
  const [aiBusy, setAiBusy] = useState(false);
  const [aiMessage, setAiMessage] = useState<string | null>(null);
  const [aiError, setAiError] = useState<string | null>(null);
  const [apiKeyInput, setApiKeyInput] = useState("");

  // Genie long-term memory state
  const [memories, setMemories] = useState<UserMemoryItem[]>([]);
  const [memLoading, setMemLoading] = useState(true);
  const [memBusy, setMemBusy] = useState(false);
  const [memError, setMemError] = useState<string | null>(null);
  const [memNotice, setMemNotice] = useState<string | null>(null);
  const [confirmClearMem, setConfirmClearMem] = useState(false);

  const loadMemories = useCallback(async () => {
    setMemLoading(true);
    try {
      const res = await api.listMemories(token);
      setMemories(res.memories);
    } catch (err) {
      setMemError(err instanceof ApiError ? err.message : "Could not load saved memories.");
    } finally {
      setMemLoading(false);
    }
  }, [token]);

  useEffect(() => {
    loadMemories();
  }, [loadMemories]);

  const handleDeleteMemory = async (id: string) => {
    setMemBusy(true);
    setMemError(null);
    setMemNotice(null);
    try {
      await api.deleteMemory(token, id);
      setMemories((prev) => prev.filter((m) => m.id !== id));
      setMemNotice("Memory deleted.");
    } catch (err) {
      setMemError(err instanceof ApiError ? err.message : "Could not delete memory.");
    } finally {
      setMemBusy(false);
    }
  };

  const handleClearMemories = async () => {
    setMemBusy(true);
    setMemError(null);
    setMemNotice(null);
    try {
      await api.clearMemories(token);
      setMemories([]);
      setConfirmClearMem(false);
      setMemNotice("All saved memories cleared.");
    } catch (err) {
      setMemError(err instanceof ApiError ? err.message : "Could not clear memories.");
    } finally {
      setMemBusy(false);
    }
  };

  const loadAiSettings = useCallback(async () => {
    setAiLoading(true);
    try {
      const status = await api.getAiSettings(token);
      setAiSettings(status);
    } catch (err) {
      setAiError(err instanceof ApiError ? err.message : "Could not load AI provider settings.");
    } finally {
      setAiLoading(false);
    }
  }, [token]);

  useEffect(() => {
    loadAiSettings();
  }, [loadAiSettings]);

  const handleSaveGeminiKey = async (e: React.FormEvent) => {
    e.preventDefault();
    const candidate = apiKeyInput.trim();
    if (!candidate) {
      setAiError("Please enter a Gemini API key.");
      return;
    }
    setAiBusy(true);
    setAiError(null);
    setAiMessage(null);
    try {
      await api.saveGeminiKey(token, candidate);
      setApiKeyInput("");
      const refreshed = await api.getAiSettings(token);
      setAiSettings(refreshed);
      setAiMessage("Personal Gemini API key validated, encrypted, and saved.");
    } catch (err) {
      setAiError(err instanceof ApiError ? err.message : "Could not save Gemini API key.");
    } finally {
      setAiBusy(false);
    }
  };

  const handleRemoveGeminiKey = async () => {
    setAiBusy(true);
    setAiError(null);
    setAiMessage(null);
    try {
      await api.deleteGeminiKey(token);
      setApiKeyInput("");
      const refreshed = await api.getAiSettings(token);
      setAiSettings(refreshed);
      setAiMessage(
        refreshed.active_key_source === "shared"
          ? "Personal key removed. Genie has switched back to the shared Gemini API key."
          : "Personal key removed. No shared Gemini key is currently configured on the server."
      );
    } catch (err) {
      setAiError(err instanceof ApiError ? err.message : "Could not remove Gemini API key.");
    } finally {
      setAiBusy(false);
    }
  };

  const toggleAllergen = (item: string) => {
    setAllergens((prev) =>
      prev.includes(item) ? prev.filter((a) => a !== item) : [...prev, item]
    );
  };

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setSaved(false);
    setError(null);
    try {
      const parsedBudget = budget.trim() ? Math.round(Number(budget)) : null;
      const updated = await api.updateProfile(token, {
        name: name.trim(),
        city,
        diet,
        allergens,
        budget: parsedBudget && parsedBudget > 0 ? parsedBudget : undefined,
        clear_budget: !parsedBudget,
        delivery_address:
          address.trim() && address.trim() !== user.delivery_address?.address
            ? { address: address.trim() }
            : undefined,
      });
      onUpdated(updated);
      setSaved(true);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to save profile.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-5 max-w-xl">
      <section className="bg-white rounded-2xl border border-slate-200 shadow-sm p-5">
      <div className="flex items-center gap-2 mb-4">
        <Shield className="w-4 h-4 text-emerald-600" />
        <div>
          <h2 className="text-base font-bold text-slate-900">Safety & Delivery Profile</h2>
          <p className="text-xs text-slate-500">
            Changes apply immediately across REST, Genie, and authenticated MCP tool calls.
          </p>
        </div>
      </div>

      <form onSubmit={handleSave} className="space-y-4">
        <div>
          <label className="block text-xs font-medium text-slate-700 mb-1">Full name</label>
          <input
            type="text"
            required
            value={name}
            onChange={(e) => setName(e.target.value)}
            className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-brand-500 focus:outline-none"
          />
        </div>

        <div className="grid grid-cols-2 gap-3">
          <div>
            <label className="block text-xs font-medium text-slate-700 mb-1">City</label>
            <select
              value={city}
              onChange={(e) => setCity(e.target.value)}
              className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm bg-white focus:border-brand-500 focus:outline-none"
            >
              {CITIES.map((c) => (
                <option key={c} value={c}>
                  {c}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label className="block text-xs font-medium text-slate-700 mb-1">
              Default budget (₹)
            </label>
            <input
              type="number"
              min={1}
              value={budget}
              onChange={(e) => setBudget(e.target.value)}
              placeholder="Optional"
              className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-brand-500 focus:outline-none"
            />
          </div>
        </div>

        <div>
          <label className="block text-xs font-medium text-slate-700 mb-1">Diet</label>
          <select
            value={diet}
            onChange={(e) => setDiet(e.target.value as DietType)}
            className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm bg-white focus:border-brand-500 focus:outline-none"
          >
            {DIETS.map((d) => (
              <option key={d.value} value={d.value}>
                {d.label}
              </option>
            ))}
          </select>
        </div>

        <div>
          <label className="block text-xs font-medium text-slate-700 mb-1.5">
            Restricted allergens
          </label>
          <div className="flex flex-wrap gap-2">
            {ALLERGENS.map((alg) => {
              const active = allergens.includes(alg);
              return (
                <button
                  key={alg}
                  type="button"
                  onClick={() => toggleAllergen(alg)}
                  className={`px-3 py-1 rounded-full text-xs font-medium border transition ${
                    active
                      ? "bg-red-50 border-red-300 text-red-700"
                      : "bg-white border-slate-200 text-slate-600 hover:border-slate-300"
                  }`}
                >
                  {alg.replace("_", " ")}
                </button>
              );
            })}
          </div>
        </div>

        <div>
          <label className="block text-xs font-medium text-slate-700 mb-1">Delivery address</label>
          <input
            type="text"
            value={address}
            onChange={(e) => setAddress(e.target.value)}
            className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-brand-500 focus:outline-none"
          />
        </div>

        {error && (
          <div className="rounded-lg bg-red-50 border border-red-200 px-3 py-2 text-xs text-red-700">
            {error}
          </div>
        )}
        {saved && (
          <div className="rounded-lg bg-emerald-50 border border-emerald-200 px-3 py-2 text-xs text-emerald-700 inline-flex items-center gap-1.5">
            <CheckCircle2 className="w-3.5 h-3.5" /> Profile updated.
          </div>
        )}

        <button
          type="submit"
          disabled={saving}
          className="rounded-lg bg-brand-500 hover:bg-brand-600 disabled:opacity-60 text-white font-semibold px-4 py-2 text-sm transition"
        >
          {saving ? "Saving..." : "Save changes"}
        </button>
      </form>
      </section>

      <section className="bg-white rounded-2xl border border-slate-200 shadow-sm p-5 space-y-4">
        <div className="flex items-start justify-between gap-3">
          <div className="flex items-center gap-2">
            <KeyRound className="w-4 h-4 text-brand-600 shrink-0" />
            <div>
              <h2 className="text-base font-bold text-slate-900">AI Provider Settings</h2>
              <p className="text-xs text-slate-500">
                Optional personal Google AI Studio Gemini API key (BYOK). External MCP tools never
                require a Gemini key.
              </p>
            </div>
          </div>
          {aiSettings && (
            <span
              className={`px-2 py-0.5 rounded-full text-[11px] font-semibold shrink-0 ${
                aiSettings.active_key_source === "personal"
                  ? "bg-indigo-50 text-indigo-700 border border-indigo-200"
                  : aiSettings.active_key_source === "shared"
                  ? "bg-emerald-50 text-emerald-700 border border-emerald-200"
                  : "bg-red-50 text-red-700 border border-red-200"
              }`}
            >
              {aiSettings.active_key_source === "personal"
                ? "Personal key"
                : aiSettings.active_key_source === "shared"
                ? "Shared key"
                : "No key"}
            </span>
          )}
        </div>

        {aiLoading ? (
          <div className="text-xs text-slate-500">Loading AI provider status...</div>
        ) : aiSettings?.active_key_source === "personal" ? (
          <div className="rounded-lg bg-indigo-50 border border-indigo-200 p-3 text-xs text-indigo-900 leading-relaxed">
            Genie is currently using your personal Gemini API key. Gemini usage and applicable
            charges or quotas are associated with your Google AI Studio project.
          </div>
        ) : aiSettings?.active_key_source === "shared" ? (
          <div className="rounded-lg bg-emerald-50 border border-emerald-200 p-3 text-xs text-emerald-900 leading-relaxed">
            Genie is currently using the shared Gemini API key provided by the Twiggy project
            owner. You can use Genie without configuring anything. Your requests consume the
            project&apos;s shared API quota.
          </div>
        ) : (
          <div className="rounded-lg bg-amber-50 border border-amber-200 p-3 text-xs text-amber-900 leading-relaxed">
            No Gemini API key is currently configured on the server. Add your personal Gemini API
            key below to chat with Genie.
          </div>
        )}

        <form onSubmit={handleSaveGeminiKey} className="space-y-3">
          <div>
            <label
              htmlFor="gemini-api-key-input"
              className="block text-xs font-medium text-slate-700 mb-1"
            >
              Personal Gemini API key (optional)
            </label>
            <input
              id="gemini-api-key-input"
              type="password"
              autoComplete="off"
              value={apiKeyInput}
              onChange={(e) => setApiKeyInput(e.target.value)}
              placeholder="Paste your Google AI Studio key"
              className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-brand-500 focus:outline-none"
            />
            <p className="text-[11px] text-slate-500 mt-1">
              Your key is encrypted with Fernet on the backend and is never displayed again or
              stored in browser storage. Validating a key makes a small Gemini API request and may
              consume quota.
            </p>
          </div>

          {aiError && (
            <div className="rounded-lg bg-red-50 border border-red-200 px-3 py-2 text-xs text-red-700">
              {aiError}
            </div>
          )}
          {aiMessage && (
            <div className="rounded-lg bg-emerald-50 border border-emerald-200 px-3 py-2 text-xs text-emerald-700 inline-flex items-center gap-1.5">
              <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
              <span>{aiMessage}</span>
            </div>
          )}

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="submit"
              disabled={aiBusy || !apiKeyInput.trim()}
              className="rounded-lg bg-slate-900 hover:bg-slate-800 disabled:opacity-60 text-white font-semibold px-4 py-2 text-xs transition"
            >
              {aiBusy ? "Validating..." : "Save and validate key"}
            </button>
            {aiSettings?.personal_key_configured && (
              <button
                type="button"
                disabled={aiBusy}
                onClick={handleRemoveGeminiKey}
                className="inline-flex items-center gap-1.5 rounded-lg border border-red-200 bg-white hover:bg-red-50 disabled:opacity-60 text-red-700 font-medium px-3 py-2 text-xs transition"
              >
                <Trash2 className="w-3.5 h-3.5" />
                Remove personal key
              </button>
            )}
          </div>
        </form>
      </section>

      <section className="bg-white rounded-2xl border border-slate-200 shadow-sm p-5 space-y-4">
        <div className="flex items-start justify-between gap-3">
          <div className="flex items-center gap-2">
            <Brain className="w-4 h-4 text-brand-600 shrink-0" />
            <div>
              <h2 className="text-base font-bold text-slate-900">Genie Memory</h2>
              <p className="text-xs text-slate-500">
                Explicit food preferences remembered across conversations (when memory scope is All
                chats). Deleting a memory does not delete past conversations or order records.
              </p>
            </div>
          </div>
          {memories.length > 0 && !confirmClearMem && (
            <button
              type="button"
              disabled={memBusy}
              onClick={() => setConfirmClearMem(true)}
              className="text-xs text-red-600 hover:text-red-800 font-medium shrink-0"
            >
              Clear all
            </button>
          )}
        </div>

        {confirmClearMem && (
          <div className="rounded-lg bg-red-50 border border-red-200 p-3 flex flex-wrap items-center justify-between gap-2 text-xs text-red-800">
            <span>Clear all saved Genie preferences? Past chats and orders stay intact.</span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={memBusy}
                onClick={handleClearMemories}
                className="px-2.5 py-1 rounded bg-red-600 text-white font-semibold hover:bg-red-700 disabled:opacity-60"
              >
                Confirm clear
              </button>
              <button
                type="button"
                disabled={memBusy}
                onClick={() => setConfirmClearMem(false)}
                className="px-2.5 py-1 rounded border border-slate-300 bg-white text-slate-600 hover:bg-slate-50"
              >
                Cancel
              </button>
            </div>
          </div>
        )}

        {memError && (
          <div className="rounded-lg bg-red-50 border border-red-200 px-3 py-2 text-xs text-red-700">
            {memError}
          </div>
        )}
        {memNotice && (
          <div className="rounded-lg bg-emerald-50 border border-emerald-200 px-3 py-2 text-xs text-emerald-700 inline-flex items-center gap-1.5">
            <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
            <span>{memNotice}</span>
          </div>
        )}

        {memLoading ? (
          <div className="text-xs text-slate-500">Loading saved preferences...</div>
        ) : memories.length === 0 ? (
          <div className="rounded-lg bg-slate-50 border border-slate-200 p-3 text-xs text-slate-500">
            No saved preferences yet. Tell Genie something like &ldquo;I like dosas&rdquo; or
            &ldquo;I prefer mild spice&rdquo; in an All chats conversation to save it here.
          </div>
        ) : (
          <ul className="space-y-2">
            {memories.map((m) => (
              <li
                key={m.id}
                className="flex items-center justify-between gap-3 rounded-lg border border-slate-200 px-3 py-2 text-xs"
              >
                <div className="min-w-0">
                  <div className="font-medium text-slate-800">{m.memory_value}</div>
                  <div className="text-[10px] text-slate-400 mt-0.5 capitalize">
                    {m.category.replace(/_/g, " ")} · saved from {m.source}
                  </div>
                </div>
                <button
                  type="button"
                  disabled={memBusy}
                  onClick={() => handleDeleteMemory(m.id)}
                  aria-label="Delete memory"
                  className="p-1.5 rounded text-slate-400 hover:text-red-600 hover:bg-red-50 transition shrink-0"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
