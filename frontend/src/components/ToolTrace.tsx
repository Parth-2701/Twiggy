"use client";

import { useState } from "react";
import { AlertTriangle, CheckCircle2, ChevronDown, ChevronRight, Wrench } from "lucide-react";
import type { ToolCallRecord } from "@/lib/types";

interface ToolTraceProps {
  toolCalls: ToolCallRecord[];
}

export function ToolTrace({ toolCalls }: ToolTraceProps) {
  const [open, setOpen] = useState(false);

  if (!toolCalls.length) return null;

  const errorCount = toolCalls.filter((t) => t.is_error).length;

  return (
    <div className="mt-2 rounded-lg border border-slate-200 bg-slate-50 text-xs overflow-hidden">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="w-full flex items-center justify-between px-3 py-1.5 text-slate-600 hover:bg-slate-100 transition"
      >
        <span className="flex items-center gap-1.5 font-medium">
          <Wrench className="w-3.5 h-3.5 text-brand-600" />
          {toolCalls.length} MCP tool {toolCalls.length === 1 ? "call" : "calls"}
          {errorCount > 0 && (
            <span className="ml-1 px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 text-[10px]">
              {errorCount} blocked
            </span>
          )}
        </span>
        {open ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
      </button>

      {open && (
        <div className="divide-y divide-slate-200 border-t border-slate-200 bg-white">
          {toolCalls.map((call, idx) => (
            <div key={`${call.tool_name}-${idx}`} className="p-2.5 space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <span className="flex items-center gap-1.5 font-mono font-semibold text-slate-800">
                  {call.is_error ? (
                    <AlertTriangle className="w-3.5 h-3.5 text-amber-600" />
                  ) : (
                    <CheckCircle2 className="w-3.5 h-3.5 text-emerald-600" />
                  )}
                  {call.tool_name}
                </span>
                <span className="text-[11px] text-slate-400">{call.latency_ms} ms</span>
              </div>
              <pre className="rounded bg-slate-50 p-2 text-[11px] text-slate-700 overflow-x-auto max-h-32">
                {JSON.stringify({ input: call.input, output: call.output }, null, 2)}
              </pre>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
