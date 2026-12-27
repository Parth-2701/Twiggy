"use client";

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import {
  Check,
  Loader2,
  Menu,
  MessageSquarePlus,
  Mic,
  Pencil,
  Send,
  Sparkles,
  Square,
  Trash2,
  Volume2,
  VolumeX,
  Wrench,
  X,
} from "lucide-react";
import { api, ApiError, streamChatMessage, streamOrderStatus } from "@/lib/api";
import type {
  CartResponse,
  ChatMessage,
  ConversationSummary,
  MemoryScope,
  ToolCallRecord,
} from "@/lib/types";
import { ToolTrace } from "./ToolTrace";

// Lightweight XSS-safe inline markdown renderer (React elements only, no dangerouslySetInnerHTML).
function renderInlineMarkdown(text: string): ReactNode[] {
  const parts: ReactNode[] = [];
  const tokenRe = /(\*\*[^*\n]+\*\*|`[^`\n]+`|\*[^*\n]+\*)/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let key = 0;
  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIndex) {
      parts.push(text.slice(lastIndex, match.index));
    }
    const raw = match[0];
    if (raw.startsWith("**") && raw.endsWith("**")) {
      parts.push(
        <strong key={key++} className="font-semibold">
          {raw.slice(2, -2)}
        </strong>
      );
    } else if (raw.startsWith("`") && raw.endsWith("`")) {
      parts.push(
        <code
          key={key++}
          className="px-1 py-0.5 rounded bg-black/5 font-mono text-[12px]"
        >
          {raw.slice(1, -1)}
        </code>
      );
    } else if (raw.startsWith("*") && raw.endsWith("*")) {
      parts.push(
        <em key={key++} className="italic">
          {raw.slice(1, -1)}
        </em>
      );
    }
    lastIndex = match.index + raw.length;
  }
  if (lastIndex < text.length) {
    parts.push(text.slice(lastIndex));
  }
  return parts;
}

function renderFormattedContent(content: string): ReactNode {
  const lines = content.split("\n");
  return lines.map((line, idx) => {
    const bulletMatch = line.match(/^(\s*)[-*]\s+(.*)$/);
    const isLast = idx === lines.length - 1;
    if (bulletMatch) {
      const indent = bulletMatch[1].length >= 2 ? "pl-5" : "pl-2";
      return (
        <div key={idx} className={`flex items-start gap-1.5 ${indent}`}>
          <span className="text-slate-500 select-none">•</span>
          <span className="min-w-0">{renderInlineMarkdown(bulletMatch[2])}</span>
        </div>
      );
    }
    if (!line.trim()) {
      return <div key={idx} className="h-2" />;
    }
    return (
      <div key={idx} className={isLast ? "" : "mb-0.5"}>
        {renderInlineMarkdown(line)}
      </div>
    );
  });
}

interface ChatPanelProps {
  token: string;
  userId: string;
  city: string;
  activeOrderId?: string | null;
  onCartUpdate: (cart: CartResponse) => void;
  onOrderActivity: (orderId?: string) => void;
}

function formatThreadTime(iso: string): string {
  try {
    const dt = new Date(iso);
    const now = new Date();
    if (dt.toDateString() === now.toDateString()) {
      return dt.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    }
    return dt.toLocaleDateString([], { month: "short", day: "numeric" });
  } catch {
    return "";
  }
}

type SpeechLang = "en-IN" | "hi-IN";

interface SpeechRecognitionAlternativeLike {
  transcript: string;
}

interface SpeechRecognitionResultLike {
  isFinal: boolean;
  length: number;
  [index: number]: SpeechRecognitionAlternativeLike;
}

interface SpeechRecognitionEventLike {
  resultIndex: number;
  results: {
    length: number;
    [index: number]: SpeechRecognitionResultLike;
  };
}

interface SpeechRecognitionErrorEventLike {
  error: string;
}

interface SpeechRecognitionLike {
  lang: string;
  continuous: boolean;
  interimResults: boolean;
  onstart: (() => void) | null;
  onresult: ((event: SpeechRecognitionEventLike) => void) | null;
  onerror: ((event: SpeechRecognitionErrorEventLike) => void) | null;
  onend: (() => void) | null;
  start: () => void;
  stop: () => void;
  abort: () => void;
}

type SpeechRecognitionCtor = new () => SpeechRecognitionLike;

function getSpeechRecognitionCtor(): SpeechRecognitionCtor | null {
  if (typeof window === "undefined") return null;
  const win = window as unknown as {
    SpeechRecognition?: SpeechRecognitionCtor;
    webkitSpeechRecognition?: SpeechRecognitionCtor;
  };
  return win.SpeechRecognition || win.webkitSpeechRecognition || null;
}

function stripMarkdownForSpeech(text: string): string {
  return text
    .replace(/\*\*([^*\n]+)\*\*/g, "$1")
    .replace(/\*([^*\n]+)\*/g, "$1")
    .replace(/`([^`\n]+)`/g, "$1")
    .replace(/^\s*[-*]\s+/gm, "")
    .replace(/\s+/g, " ")
    .trim();
}

function pickSpeechVoice(
  text: string,
  voices: SpeechSynthesisVoice[]
): { voice: SpeechSynthesisVoice; lang: string } | null {
  const hasDevanagari = /[\u0900-\u097F]/.test(text);
  if (hasDevanagari) {
    const exact = voices.find((v) => v.lang.toLowerCase() === "hi-in");
    if (exact) return { voice: exact, lang: exact.lang };
    const anyHi = voices.find((v) => v.lang.toLowerCase().startsWith("hi"));
    if (anyHi) return { voice: anyHi, lang: anyHi.lang };
    return null;
  }
  const enIn = voices.find((v) => v.lang.toLowerCase() === "en-in");
  if (enIn) return { voice: enIn, lang: enIn.lang };
  const enPref = voices.find((v) =>
    ["en-gb", "en-us"].includes(v.lang.toLowerCase())
  );
  if (enPref) return { voice: enPref, lang: enPref.lang };
  const anyEn = voices.find((v) => v.lang.toLowerCase().startsWith("en"));
  if (anyEn) return { voice: anyEn, lang: anyEn.lang };
  return null;
}

const STARTER_PROMPTS = [
  "Order something spicy under ₹300 in 30 minutes",
  "Get me a light Jain lunch",
  "Something nice",
  "Show me top-rated open restaurants",
];

export function ChatPanel({
  token,
  userId,
  city,
  activeOrderId,
  onCartUpdate,
  onOrderActivity,
}: ChatPanelProps) {
  const lastConvStorageKey = `twiggy_genie_last_conv_${userId}`;

  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
  const [memoryScope, setMemoryScope] = useState<MemoryScope>("all_chats");
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [loadingThreads, setLoadingThreads] = useState(true);
  const [loadingThreadId, setLoadingThreadId] = useState<string | null>(null);
  const [threadError, setThreadError] = useState<string | null>(null);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editingTitle, setEditingTitle] = useState("");
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [updatingScope, setUpdatingScope] = useState(false);

  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [activeTool, setActiveTool] = useState<string | null>(null);
  const [speechLang, setSpeechLang] = useState<SpeechLang>("en-IN");
  const [sttSupported, setSttSupported] = useState(false);
  const [ttsSupported, setTtsSupported] = useState(false);
  const [isListening, setIsListening] = useState(false);
  const [isSpeaking, setIsSpeaking] = useState(false);
  const [voiceOutputEnabled, setVoiceOutputEnabled] = useState(false);
  const [voiceError, setVoiceError] = useState<string | null>(null);
  const [availableVoices, setAvailableVoices] = useState<SpeechSynthesisVoice[]>([]);

  const bottomRef = useRef<HTMLDivElement | null>(null);
  const seenStatusEventIds = useRef<Set<string>>(new Set());
  const recognitionRef = useRef<SpeechRecognitionLike | null>(null);
  const baseInputRef = useRef("");
  const finalTranscriptRef = useRef("");
  const voiceOutputEnabledRef = useRef(false);
  const availableVoicesRef = useRef<SpeechSynthesisVoice[]>([]);

  const persistLastConvId = useCallback(
    (id: string | null) => {
      try {
        if (id) window.localStorage.setItem(lastConvStorageKey, id);
        else window.localStorage.removeItem(lastConvStorageKey);
      } catch {
        // ignore storage errors
      }
    },
    [lastConvStorageKey]
  );

  const refreshConversations = useCallback(async () => {
    try {
      const res = await api.listConversations(token);
      setConversations(res.conversations);
      return res.conversations;
    } catch {
      return [] as ConversationSummary[];
    }
  }, [token]);

  useEffect(() => {
    voiceOutputEnabledRef.current = voiceOutputEnabled;
  }, [voiceOutputEnabled]);

  useEffect(() => {
    availableVoicesRef.current = availableVoices;
  }, [availableVoices]);

  useEffect(() => {
    setSttSupported(getSpeechRecognitionCtor() !== null);
    if (typeof window !== "undefined" && "speechSynthesis" in window) {
      setTtsSupported(true);
      const loadVoices = () => {
        setAvailableVoices(window.speechSynthesis.getVoices());
      };
      loadVoices();
      window.speechSynthesis.addEventListener("voiceschanged", loadVoices);
      return () => {
        window.speechSynthesis.removeEventListener("voiceschanged", loadVoices);
        window.speechSynthesis.cancel();
        if (recognitionRef.current) {
          recognitionRef.current.onstart = null;
          recognitionRef.current.onresult = null;
          recognitionRef.current.onerror = null;
          recognitionRef.current.onend = null;
          recognitionRef.current.abort();
          recognitionRef.current = null;
        }
      };
    }
    return () => {
      if (recognitionRef.current) {
        recognitionRef.current.onstart = null;
        recognitionRef.current.onresult = null;
        recognitionRef.current.onerror = null;
        recognitionRef.current.onend = null;
        recognitionRef.current.abort();
        recognitionRef.current = null;
      }
    };
  }, []);

  const stopSpeaking = useCallback(() => {
    if (typeof window !== "undefined" && "speechSynthesis" in window) {
      window.speechSynthesis.cancel();
    }
    setIsSpeaking(false);
  }, []);

  const speakCompletedReply = useCallback((rawReply: string) => {
    if (!voiceOutputEnabledRef.current) return;
    if (typeof window === "undefined" || !("speechSynthesis" in window)) return;
    const cleaned = stripMarkdownForSpeech(rawReply);
    if (!cleaned) return;

    const voices =
      availableVoicesRef.current.length > 0
        ? availableVoicesRef.current
        : window.speechSynthesis.getVoices();
    const chosen = voices.length > 0 ? pickSpeechVoice(cleaned, voices) : null;
    // Gracefully stay text-only if the browser loaded voices and none match the reply language
    if (voices.length > 0 && !chosen) return;

    window.speechSynthesis.cancel();
    const utterance = new SpeechSynthesisUtterance(cleaned);
    if (chosen) {
      utterance.voice = chosen.voice;
      utterance.lang = chosen.lang;
    } else {
      utterance.lang = /[\u0900-\u097F]/.test(cleaned) ? "hi-IN" : "en-IN";
    }
    utterance.onstart = () => setIsSpeaking(true);
    utterance.onend = () => setIsSpeaking(false);
    utterance.onerror = () => setIsSpeaking(false);
    window.speechSynthesis.speak(utterance);
  }, []);

  const stopListening = useCallback(() => {
    if (recognitionRef.current) {
      try {
        recognitionRef.current.stop();
      } catch {
        // ignore if already stopped
      }
    }
  }, []);

  const toggleListening = () => {
    if (sending) return;
    setVoiceError(null);

    if (isListening || recognitionRef.current) {
      stopListening();
      return;
    }

    const Ctor = getSpeechRecognitionCtor();
    if (!Ctor) {
      setVoiceError(
        "Voice input is not supported in this browser. You can still type your message normally."
      );
      return;
    }

    stopSpeaking();
    baseInputRef.current = input;
    finalTranscriptRef.current = "";

    const rec = new Ctor();
    rec.lang = speechLang;
    rec.continuous = true;
    rec.interimResults = true;

    rec.onstart = () => {
      setIsListening(true);
      setVoiceError(null);
    };

    rec.onresult = (event) => {
      let interim = "";
      for (let i = event.resultIndex; i < event.results.length; i++) {
        const res = event.results[i];
        const phrase = res[0]?.transcript ?? "";
        if (res.isFinal) {
          finalTranscriptRef.current = [finalTranscriptRef.current.trim(), phrase.trim()]
            .filter(Boolean)
            .join(" ");
        } else {
          interim += phrase;
        }
      }
      // Always populate the input for review/editing — NEVER auto-submit.
      const combined = [
        baseInputRef.current.trim(),
        finalTranscriptRef.current.trim(),
        interim.trim(),
      ]
        .filter(Boolean)
        .join(" ");
      setInput(combined);
    };

    rec.onerror = (event) => {
      if (event.error === "aborted") return;
      if (event.error === "not-allowed" || event.error === "service-not-allowed") {
        setVoiceError(
          "Microphone permission was denied. Allow microphone access in your browser settings or type normally."
        );
      } else if (event.error === "audio-capture") {
        setVoiceError("No microphone was found. Connect a microphone or type normally.");
      } else if (event.error === "no-speech") {
        setVoiceError("No speech detected. Try again or type your message normally.");
      } else if (event.error === "network") {
        setVoiceError("Speech recognition service could not be reached. Please type normally.");
      } else {
        setVoiceError("Voice recognition failed. Please try again or type normally.");
      }
    };

    rec.onend = () => {
      recognitionRef.current = null;
      setIsListening(false);
    };

    recognitionRef.current = rec;
    try {
      rec.start();
    } catch {
      recognitionRef.current = null;
      setIsListening(false);
      setVoiceError("Could not start voice recognition. Please try again or type normally.");
    }
  };

  const toggleVoiceOutput = () => {
    if (voiceOutputEnabled) {
      stopSpeaking();
      setVoiceOutputEnabled(false);
    } else {
      setVoiceError(null);
      setVoiceOutputEnabled(true);
    }
  };

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, activeTool]);

  // Subscribe to pushed SSE order-status updates for the active order
  useEffect(() => {
    if (!activeOrderId) return;
    const controller = new AbortController();
    let lastEventId: string | null = null;
    let cancelled = false;

    const connect = async () => {
      try {
        await streamOrderStatus(
          token,
          activeOrderId,
          (ev) => {
            lastEventId = ev.event_id;
            if (seenStatusEventIds.current.has(ev.event_id)) return;
            seenStatusEventIds.current.add(ev.event_id);
            setMessages((prev) => [
              ...prev,
              {
                id: `ord-${ev.event_id}`,
                role: "assistant",
                content: `Order Update (${ev.new_status.replace(/_/g, " ")}): ${ev.message}`,
              },
            ]);
            onOrderActivity();
          },
          { signal: controller.signal, lastEventId }
        );
      } catch {
        if (!cancelled && !controller.signal.aborted) {
          // One clean reconnect attempt with Last-Event-ID handled transparently
          setTimeout(() => {
            if (!cancelled && !controller.signal.aborted) connect();
          }, 2000);
        }
      }
    };

    connect();
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [token, activeOrderId, onOrderActivity]);

  const sendMessage = async (rawText: string) => {
    const text = rawText.trim();
    if (!text || sending) return;

    if (recognitionRef.current) {
      stopListening();
    }
    stopSpeaking();
    setVoiceError(null);

    const userMsg: ChatMessage = {
      id: `u-${Date.now()}`,
      role: "user",
      content: text,
    };
    const assistantId = `a-${Date.now() + 1}`;
    const liveTools: ToolCallRecord[] = [];

    setInput("");
    setSending(true);
    setActiveTool(null);
    setMessages((prev) => [
      ...prev,
      userMsg,
      { id: assistantId, role: "assistant", content: "", toolCalls: [] },
    ]);

    try {
      await streamChatMessage(token, text, conversationId, {
        onConversation: (id) => {
          setConversationId(id);
          persistLastConvId(id);
        },
        onToolStart: (toolName) => setActiveTool(toolName),
        onToolEnd: (record) => {
          const idx = record.call_id
            ? liveTools.findIndex((t) => t.call_id === record.call_id)
            : -1;
          if (idx >= 0) {
            liveTools[idx] = record;
          } else {
            liveTools.push(record);
          }
          setActiveTool(null);
          setMessages((prev) =>
            prev.map((m) =>
              m.id === assistantId ? { ...m, toolCalls: [...liveTools] } : m
            )
          );
          if (record.tool_name === "place_order" && !record.is_error) {
            const out = record.output as { order_id?: string } | null;
            onOrderActivity(out?.order_id);
          } else if (record.tool_name === "cancel_order") {
            onOrderActivity();
          }
        },
        onToken: (delta) => {
          setMessages((prev) =>
            prev.map((m) =>
              m.id === assistantId ? { ...m, content: m.content + delta } : m
            )
          );
        },
        onCart: (cart) => onCartUpdate(cart),
        onDone: (payload) => {
          setConversationId(payload.conversation_id);
          persistLastConvId(payload.conversation_id);
          if (payload.memory_scope) {
            setMemoryScope(payload.memory_scope);
          }
          setMessages((prev) =>
            prev.map((m) =>
              m.id === assistantId
                ? {
                    ...m,
                    content: payload.reply,
                    toolCalls: payload.tool_calls,
                    latencyMs: payload.latency_ms,
                  }
                : m
            )
          );
          refreshConversations();
          // Speak ONLY the completed reply (never streaming fragments, tool traces, or errors)
          speakCompletedReply(payload.reply);
        },
        onError: (_code, message) => {
          setMessages((prev) =>
            prev.map((m) =>
              m.id === assistantId
                ? { ...m, content: message, isError: true }
                : m
            )
          );
        },
      });
    } catch (err) {
      const msg =
        err instanceof ApiError
          ? err.status === 503
            ? "Genie LLM isn't configured yet. Add your free-tier GEMINI_API_KEY to .env and restart the backend — Explore, Cart, Orders, and MCP all work right now."
            : err.message
          : "Could not reach the backend.";
      setMessages((prev) =>
        prev.map((m) =>
          m.id === assistantId ? { ...m, content: msg, isError: true } : m
        )
      );
    } finally {
      setSending(false);
      setActiveTool(null);
    }
  };

  const openConversation = useCallback(
    async (id: string) => {
      if (sending) return;
      stopListening();
      stopSpeaking();
      setVoiceError(null);
      setThreadError(null);
      setLoadingThreadId(id);
      try {
        const detail = await api.getConversation(token, id);
        setConversationId(detail.conversation_id);
        setMemoryScope(detail.memory_scope);
        setMessages(
          (detail.messages || []).map((m, idx) => ({
            id: `hist-${detail.conversation_id}-${idx}`,
            role: m.role === "human" ? "user" : "assistant",
            content: m.content,
          }))
        );
        setActiveTool(null);
        persistLastConvId(detail.conversation_id);
        setDrawerOpen(false);
      } catch (err) {
        setThreadError(
          err instanceof ApiError ? err.message : "Could not load that conversation."
        );
      } finally {
        setLoadingThreadId(null);
      }
    },
    [persistLastConvId, sending, stopListening, stopSpeaking, token]
  );

  // Restore last active conversation (or most recent) on login/refresh (Strict-Mode safe)
  useEffect(() => {
    let cancelled = false;
    (async () => {
      setLoadingThreads(true);
      try {
        const list = await refreshConversations();
        if (cancelled) return;
        let savedId: string | null = null;
        try {
          savedId = window.localStorage.getItem(lastConvStorageKey);
        } catch {
          savedId = null;
        }
        const match =
          (savedId && list.find((c) => c.conversation_id === savedId)) || list[0] || null;
        if (match) {
          const detail = await api.getConversation(token, match.conversation_id);
          if (cancelled) return;
          setConversationId(detail.conversation_id);
          setMemoryScope(detail.memory_scope);
          setMessages(
            (detail.messages || []).map((m, idx) => ({
              id: `hist-${detail.conversation_id}-${idx}`,
              role: m.role === "human" ? "user" : "assistant",
              content: m.content,
            }))
          );
          persistLastConvId(detail.conversation_id);
        }
      } catch {
        // start with empty chat gracefully
      } finally {
        if (!cancelled) setLoadingThreads(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [lastConvStorageKey, persistLastConvId, refreshConversations, token]);

  const handleNewChat = async () => {
    if (sending) return;
    stopListening();
    stopSpeaking();
    setVoiceError(null);
    setThreadError(null);
    setEditingId(null);
    setDeletingId(null);
    try {
      const created = await api.createConversation(token, { memory_scope: "all_chats" });
      setConversations((prev) => [created, ...prev]);
      setConversationId(created.conversation_id);
      setMemoryScope(created.memory_scope);
      setMessages([]);
      setInput("");
      setActiveTool(null);
      persistLastConvId(created.conversation_id);
      setDrawerOpen(false);
    } catch (err) {
      setThreadError(err instanceof ApiError ? err.message : "Could not create a new chat.");
    }
  };

  const handleToggleMemoryScope = async () => {
    if (updatingScope || sending) return;
    const nextScope: MemoryScope = memoryScope === "all_chats" ? "thread_only" : "all_chats";
    setUpdatingScope(true);
    setThreadError(null);
    try {
      if (!conversationId) {
        const created = await api.createConversation(token, { memory_scope: nextScope });
        setConversations((prev) => [created, ...prev]);
        setConversationId(created.conversation_id);
        setMemoryScope(created.memory_scope);
        persistLastConvId(created.conversation_id);
      } else {
        const updated = await api.updateConversation(token, conversationId, {
          memory_scope: nextScope,
        });
        setMemoryScope(updated.memory_scope);
        setConversations((prev) =>
          prev.map((c) => (c.conversation_id === updated.conversation_id ? updated : c))
        );
      }
    } catch (err) {
      setThreadError(
        err instanceof ApiError ? err.message : "Could not update memory scope."
      );
    } finally {
      setUpdatingScope(false);
    }
  };

  const handleRenameSubmit = async (id: string) => {
    const cleaned = editingTitle.trim();
    if (!cleaned) {
      setEditingId(null);
      return;
    }
    try {
      const updated = await api.updateConversation(token, id, { title: cleaned });
      setConversations((prev) =>
        prev.map((c) => (c.conversation_id === updated.conversation_id ? updated : c))
      );
    } catch (err) {
      setThreadError(err instanceof ApiError ? err.message : "Could not rename chat.");
    } finally {
      setEditingId(null);
    }
  };

  const handleDeleteConfirm = async (id: string) => {
    stopListening();
    stopSpeaking();
    try {
      await api.deleteConversation(token, id);
      const remaining = conversations.filter((c) => c.conversation_id !== id);
      setConversations(remaining);
      setDeletingId(null);
      if (conversationId === id) {
        if (remaining.length > 0) {
          await openConversation(remaining[0].conversation_id);
        } else {
          setConversationId(null);
          setMemoryScope("all_chats");
          setMessages([]);
          persistLastConvId(null);
        }
      }
    } catch (err) {
      setThreadError(err instanceof ApiError ? err.message : "Could not delete chat.");
    }
  };

  const sidebarContent = (
    <div className="flex flex-col h-full">
      <div className="p-2.5 border-b border-slate-100 flex items-center justify-between gap-2">
        <button
          type="button"
          disabled={sending}
          onClick={handleNewChat}
          className="flex-1 inline-flex items-center justify-center gap-1.5 rounded-lg bg-slate-900 hover:bg-slate-800 disabled:opacity-50 text-white text-xs font-semibold py-2 px-2.5 transition"
        >
          <MessageSquarePlus className="w-3.5 h-3.5" />
          New chat
        </button>
        <button
          type="button"
          onClick={() => setDrawerOpen(false)}
          className="md:hidden p-1.5 rounded-lg text-slate-500 hover:bg-slate-100"
          aria-label="Close conversations"
        >
          <X className="w-4 h-4" />
        </button>
      </div>
      <div className="flex-1 overflow-y-auto p-2 space-y-1">
        {loadingThreads ? (
          <div className="text-[11px] text-slate-400 px-2 py-3">Loading chats…</div>
        ) : conversations.length === 0 ? (
          <div className="text-[11px] text-slate-400 px-2 py-3">
            No previous conversations yet.
          </div>
        ) : (
          conversations.map((c) => {
            const isActive = c.conversation_id === conversationId;
            const isEditing = editingId === c.conversation_id;
            const isDeleting = deletingId === c.conversation_id;
            return (
              <div
                key={c.conversation_id}
                className={`group rounded-lg border px-2 py-1.5 text-xs transition ${
                  isActive
                    ? "bg-orange-50 border-brand-200 text-slate-900"
                    : "bg-white border-transparent hover:bg-slate-50 text-slate-700"
                }`}
              >
                {isEditing ? (
                  <form
                    onSubmit={(e) => {
                      e.preventDefault();
                      handleRenameSubmit(c.conversation_id);
                    }}
                    className="flex items-center gap-1"
                  >
                    <input
                      type="text"
                      value={editingTitle}
                      onChange={(e) => setEditingTitle(e.target.value)}
                      autoFocus
                      maxLength={80}
                      className="flex-1 min-w-0 rounded border border-brand-300 px-1.5 py-0.5 text-xs focus:outline-none"
                    />
                    <button
                      type="submit"
                      className="p-0.5 text-emerald-600 hover:text-emerald-800"
                      aria-label="Save title"
                    >
                      <Check className="w-3.5 h-3.5" />
                    </button>
                    <button
                      type="button"
                      onClick={() => setEditingId(null)}
                      className="p-0.5 text-slate-400 hover:text-slate-700"
                      aria-label="Cancel rename"
                    >
                      <X className="w-3.5 h-3.5" />
                    </button>
                  </form>
                ) : isDeleting ? (
                  <div className="flex items-center justify-between gap-1 text-[11px] text-red-700">
                    <span className="truncate">Delete chat?</span>
                    <div className="flex items-center gap-1 shrink-0">
                      <button
                        type="button"
                        onClick={() => handleDeleteConfirm(c.conversation_id)}
                        className="px-1.5 py-0.5 rounded bg-red-600 text-white font-semibold"
                      >
                        Yes
                      </button>
                      <button
                        type="button"
                        onClick={() => setDeletingId(null)}
                        className="px-1.5 py-0.5 rounded border border-slate-300 bg-white text-slate-600"
                      >
                        No
                      </button>
                    </div>
                  </div>
                ) : (
                  <div className="flex items-start justify-between gap-1">
                    <button
                      type="button"
                      disabled={loadingThreadId === c.conversation_id}
                      onClick={() => openConversation(c.conversation_id)}
                      className="flex-1 min-w-0 text-left"
                    >
                      <div className="font-medium truncate">{c.title}</div>
                      <div className="flex items-center gap-1.5 text-[10px] text-slate-400 mt-0.5">
                        <span>{formatThreadTime(c.updated_at)}</span>
                        {c.memory_scope === "thread_only" && (
                          <span className="px-1 py-0 rounded bg-slate-200 text-slate-600">
                            Thread only
                          </span>
                        )}
                      </div>
                    </button>
                    <div className="flex items-center gap-0.5 opacity-80 md:opacity-0 md:group-hover:opacity-100 transition shrink-0">
                      <button
                        type="button"
                        onClick={() => {
                          setDeletingId(null);
                          setEditingId(c.conversation_id);
                          setEditingTitle(c.title);
                        }}
                        className="p-1 rounded hover:bg-slate-200/70 text-slate-400 hover:text-slate-700"
                        aria-label="Rename conversation"
                      >
                        <Pencil className="w-3 h-3" />
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          setEditingId(null);
                          setDeletingId(c.conversation_id);
                        }}
                        className="p-1 rounded hover:bg-red-100 text-slate-400 hover:text-red-600"
                        aria-label="Delete conversation"
                      >
                        <Trash2 className="w-3 h-3" />
                      </button>
                    </div>
                  </div>
                )}
              </div>
            );
          })
        )}
      </div>
    </div>
  );

  return (
    <section className="relative bg-white rounded-2xl border border-slate-200 shadow-sm flex h-[calc(100vh-7.5rem)] overflow-hidden">
      {/* Desktop conversation sidebar */}
      <aside className="hidden md:flex md:flex-col w-56 shrink-0 border-r border-slate-100 bg-slate-50/40">
        {sidebarContent}
      </aside>

      {/* Mobile conversation drawer */}
      {drawerOpen && (
        <div className="md:hidden fixed inset-0 z-40 flex">
          <div
            className="fixed inset-0 bg-black/30"
            onClick={() => setDrawerOpen(false)}
          />
          <aside className="relative z-50 w-64 max-w-[80vw] bg-white h-full shadow-xl border-r border-slate-200">
            {sidebarContent}
          </aside>
        </div>
      )}

      <div className="flex-1 min-w-0 flex flex-col">
      <div className="px-3 sm:px-4 py-3 border-b border-slate-100 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <button
            type="button"
            onClick={() => setDrawerOpen(true)}
            className="md:hidden p-1.5 rounded-lg border border-slate-200 text-slate-600 hover:bg-slate-50"
            aria-label="Open conversations"
          >
            <Menu className="w-4 h-4" />
          </button>
          <Sparkles className="w-4 h-4 text-brand-500 shrink-0" />
          <h2 className="font-semibold text-sm text-slate-900 truncate">Genie Assistant</h2>
          <span className="hidden sm:inline text-[11px] text-slate-400">· {city} · via /mcp</span>
        </div>
        <div className="flex items-center gap-1.5 sm:gap-2 flex-wrap">
          <button
            type="button"
            disabled={updatingScope || sending}
            onClick={handleToggleMemoryScope}
            aria-pressed={memoryScope === "all_chats"}
            title="Use memories from other chats (saved preferences and past orders)"
            className={`inline-flex items-center gap-1 px-2 py-1 rounded-lg text-[11px] font-medium border transition ${
              memoryScope === "all_chats"
                ? "bg-emerald-50 border-emerald-200 text-emerald-800"
                : "bg-slate-100 border-slate-300 text-slate-700"
            } disabled:opacity-60`}
          >
            <span>
              {memoryScope === "all_chats"
                ? "Memory: All chats"
                : "Memory: This chat only"}
            </span>
          </button>
          {ttsSupported && (
            <>
              <button
                type="button"
                onClick={toggleVoiceOutput}
                title={
                  voiceOutputEnabled
                    ? "Mute spoken assistant replies"
                    : "Enable spoken assistant replies (browser speech synthesis)"
                }
                aria-label={
                  voiceOutputEnabled ? "Disable spoken replies" : "Enable spoken replies"
                }
                aria-pressed={voiceOutputEnabled}
                className={`inline-flex items-center gap-1 px-2 py-1 rounded-lg text-xs font-medium border transition ${
                  voiceOutputEnabled
                    ? "bg-brand-50 border-brand-200 text-brand-700"
                    : "bg-white border-slate-200 text-slate-500 hover:text-slate-800 hover:border-slate-300"
                }`}
              >
                {voiceOutputEnabled ? (
                  <Volume2 className="w-3.5 h-3.5" />
                ) : (
                  <VolumeX className="w-3.5 h-3.5" />
                )}
                <span className="hidden sm:inline">
                  {voiceOutputEnabled ? "Voice on" : "Voice off"}
                </span>
              </button>
              {isSpeaking && (
                <button
                  type="button"
                  onClick={stopSpeaking}
                  title="Stop speaking"
                  aria-label="Stop speaking"
                  className="inline-flex items-center gap-1 px-2 py-1 rounded-lg text-xs font-medium bg-red-50 border border-red-200 text-red-700 hover:bg-red-100 transition"
                >
                  <Square className="w-3 h-3 fill-current" />
                  <span className="hidden sm:inline">Stop</span>
                </button>
              )}
            </>
          )}
        </div>
      </div>

      {threadError && (
        <div className="mx-3 mt-2 rounded-lg bg-red-50 border border-red-200 px-3 py-1.5 text-xs text-red-700 flex items-center justify-between gap-2">
          <span>{threadError}</span>
          <button
            type="button"
            onClick={() => setThreadError(null)}
            className="font-semibold text-red-500 hover:text-red-800"
          >
            ×
          </button>
        </div>
      )}

      <div className="flex-1 overflow-y-auto p-4 space-y-4">
        {messages.length === 0 ? (
          <div className="h-full flex flex-col items-center justify-center text-center max-w-md mx-auto py-8">
            <div className="w-12 h-12 rounded-2xl bg-brand-50 text-brand-600 flex items-center justify-center mb-3">
              <Sparkles className="w-6 h-6" />
            </div>
            <h3 className="text-base font-semibold text-slate-900">What are you craving?</h3>
            <p className="text-xs text-slate-500 mt-1">
              Genie uses the exact same authenticated MCP tools as Claude & Cursor. Supports
              multi-turn edits and Hinglish.
            </p>
            <div className="mt-5 flex flex-wrap justify-center gap-2">
              {STARTER_PROMPTS.map((p) => (
                <button
                  key={p}
                  type="button"
                  onClick={() => sendMessage(p)}
                  className="text-xs px-3 py-1.5 rounded-full border border-slate-200 bg-slate-50 hover:bg-orange-50 hover:border-brand-300 text-slate-700 transition"
                >
                  {p}
                </button>
              ))}
            </div>
          </div>
        ) : (
          messages.map((msg) => (
            <div
              key={msg.id}
              className={`flex ${msg.role === "user" ? "justify-end" : "justify-start"}`}
            >
              <div className={`max-w-[85%] ${msg.role === "user" ? "items-end" : "items-start"}`}>
                <div
                  className={`rounded-2xl px-3.5 py-2.5 text-sm whitespace-pre-wrap leading-relaxed ${
                    msg.role === "user"
                      ? "bg-brand-500 text-white rounded-br-sm"
                      : msg.isError
                      ? "bg-amber-50 border border-amber-200 text-amber-900 rounded-bl-sm"
                      : "bg-slate-100 text-slate-900 rounded-bl-sm"
                  }`}
                >
                  {msg.content ? (
                    msg.role === "assistant" && !msg.isError ? (
                      renderFormattedContent(msg.content)
                    ) : (
                      msg.content
                    )
                  ) : (
                    <span className="inline-flex items-center gap-1.5 text-slate-400 text-xs">
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                      {activeTool ? `Calling ${activeTool}...` : "Thinking..."}
                    </span>
                  )}
                </div>
                {msg.role === "assistant" && msg.toolCalls && msg.toolCalls.length > 0 && (
                  <ToolTrace toolCalls={msg.toolCalls} />
                )}
                {msg.latencyMs !== undefined && (
                  <div className="mt-1 text-[10px] text-slate-400">
                    {(msg.latencyMs / 1000).toFixed(2)}s
                  </div>
                )}
              </div>
            </div>
          ))
        )}

        {activeTool && (
          <div className="inline-flex items-center gap-1.5 text-xs text-brand-700 bg-orange-50 border border-orange-200 rounded-full px-3 py-1">
            <Wrench className="w-3 h-3 animate-pulse" />
            Running <span className="font-mono font-semibold">{activeTool}</span> via MCP…
          </div>
        )}

        <div ref={bottomRef} />
      </div>

      <div className="p-3 border-t border-slate-100 space-y-2">
        {(isListening || voiceError) && (
          <div
            role="status"
            className={`text-[11px] px-2.5 py-1.5 rounded-lg flex items-center justify-between gap-2 ${
              voiceError
                ? "bg-red-50 border border-red-200 text-red-700"
                : "bg-brand-50 border border-brand-200 text-brand-800"
            }`}
          >
            <span className="inline-flex items-center gap-1.5">
              {isListening && !voiceError && (
                <span className="w-2 h-2 rounded-full bg-red-500 animate-pulse" />
              )}
              {voiceError
                ? voiceError
                : `Listening (${speechLang === "hi-IN" ? "Hindi / India" : "English / India"}) — review text before pressing Send.`}
            </span>
            {voiceError && (
              <button
                type="button"
                onClick={() => setVoiceError(null)}
                className="text-red-500 hover:text-red-800 font-semibold"
                aria-label="Dismiss voice notice"
              >
                ×
              </button>
            )}
          </div>
        )}

        <form
          onSubmit={(e) => {
            e.preventDefault();
            sendMessage(input);
          }}
          className="flex items-center gap-1.5 sm:gap-2"
        >
          <select
            value={speechLang}
            onChange={(e) => setSpeechLang(e.target.value as SpeechLang)}
            disabled={sending || isListening || !sttSupported}
            aria-label="Speech input language"
            title="Select speech input language (English India or Hindi India)"
            className="rounded-xl border border-slate-300 bg-white px-2 py-2.5 text-xs font-medium text-slate-700 focus:border-brand-500 focus:outline-none disabled:opacity-50"
          >
            <option value="en-IN">EN</option>
            <option value="hi-IN">HI</option>
          </select>
          <button
            type="button"
            onClick={toggleListening}
            disabled={sending}
            aria-label={isListening ? "Stop voice input" : "Start voice input"}
            aria-pressed={isListening}
            title={
              !sttSupported
                ? "Voice input is not supported in this browser — type normally"
                : isListening
                ? "Stop recording (transcript stays in input for review)"
                : "Speak your request (never auto-sends or places orders)"
            }
            className={`rounded-xl p-2.5 border transition shrink-0 ${
              isListening
                ? "bg-red-500 border-red-500 text-white animate-pulse shadow-sm"
                : sttSupported
                ? "bg-white border-slate-300 text-slate-600 hover:bg-slate-50 hover:text-brand-600 hover:border-brand-300"
                : "bg-slate-100 border-slate-200 text-slate-400 cursor-not-allowed"
            } disabled:opacity-50`}
          >
            {isListening ? (
              <Square className="w-4 h-4 fill-current" />
            ) : (
              <Mic className="w-4 h-4" />
            )}
          </button>
          <input
            type="text"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            disabled={sending}
            placeholder='Ask Genie... e.g. "make it two" or "jain food under 300"'
            className="flex-1 min-w-0 rounded-xl border border-slate-300 px-3.5 py-2.5 text-sm focus:border-brand-500 focus:outline-none focus:ring-2 focus:ring-brand-500/20"
          />
          <button
            type="submit"
            disabled={sending || !input.trim()}
            className="rounded-xl bg-brand-500 hover:bg-brand-600 disabled:opacity-50 text-white p-2.5 transition shadow-sm shrink-0"
            aria-label="Send message"
          >
            {sending ? <Loader2 className="w-4 h-4 animate-spin" /> : <Send className="w-4 h-4" />}
          </button>
        </form>

        <p className="text-[10px] text-slate-400 leading-tight px-1">
          Voice recognition may use your browser&apos;s speech service. Microphone access is
          required. You can also type normally.
        </p>
      </div>
      </div>
    </section>
  );
}
