"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { Loader2, RotateCcw, Send, Sparkles, Wrench } from "lucide-react";
import { ApiError, streamChatMessage, streamOrderStatus } from "@/lib/api";
import type { CartResponse, ChatMessage, ToolCallRecord } from "@/lib/types";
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
  city: string;
  activeOrderId?: string | null;
  onCartUpdate: (cart: CartResponse) => void;
  onOrderActivity: (orderId?: string) => void;
}

const STARTER_PROMPTS = [
  "Order something spicy under ₹300 in 30 minutes",
  "Get me a light Jain lunch",
  "Something nice",
  "Show me top-rated open restaurants",
];

export function ChatPanel({
  token,
  city,
  activeOrderId,
  onCartUpdate,
  onOrderActivity,
}: ChatPanelProps) {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [activeTool, setActiveTool] = useState<string | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const seenStatusEventIds = useRef<Set<string>>(new Set());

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
        onConversation: (id) => setConversationId(id),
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

  const resetChat = () => {
    setMessages([]);
    setConversationId(null);
    setActiveTool(null);
  };

  return (
    <section className="bg-white rounded-2xl border border-slate-200 shadow-sm flex flex-col h-[calc(100vh-7.5rem)]">
      <div className="px-4 py-3 border-b border-slate-100 flex items-center justify-between">
        <div className="flex items-center gap-2">
          <Sparkles className="w-4 h-4 text-brand-500" />
          <h2 className="font-semibold text-sm text-slate-900">Genie Assistant</h2>
          <span className="text-[11px] text-slate-400">· {city} · via /mcp</span>
        </div>
        {messages.length > 0 && (
          <button
            type="button"
            disabled={sending}
            onClick={resetChat}
            className="inline-flex items-center gap-1 text-xs text-slate-500 hover:text-slate-800"
          >
            <RotateCcw className="w-3.5 h-3.5" /> New chat
          </button>
        )}
      </div>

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

      <form
        onSubmit={(e) => {
          e.preventDefault();
          sendMessage(input);
        }}
        className="p-3 border-t border-slate-100 flex items-center gap-2"
      >
        <input
          type="text"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          disabled={sending}
          placeholder='Ask Genie... e.g. "make it two" or "jain food under 300"'
          className="flex-1 rounded-xl border border-slate-300 px-3.5 py-2.5 text-sm focus:border-brand-500 focus:outline-none focus:ring-2 focus:ring-brand-500/20"
        />
        <button
          type="submit"
          disabled={sending || !input.trim()}
          className="rounded-xl bg-brand-500 hover:bg-brand-600 disabled:opacity-50 text-white p-2.5 transition shadow-sm"
          aria-label="Send message"
        >
          {sending ? <Loader2 className="w-4 h-4 animate-spin" /> : <Send className="w-4 h-4" />}
        </button>
      </form>
    </section>
  );
}
