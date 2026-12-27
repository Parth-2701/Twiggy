import type {
  AiSettings,
  CartResponse,
  ConversationDetail,
  ConversationSummary,
  DietType,
  MemoryScope,
  MenuResponse,
  OrderResponse,
  PreviewOrderResponse,
  RestaurantSummary,
  ToolCallRecord,
  UserMemoryItem,
  UserProfile,
} from "./types";

const API_BASE = (process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000").replace(/\/+$/, "");

export class ApiError extends Error {
  status: number;
  code: string;

  constructor(message: string, status: number, code = "API_ERROR") {
    super(message);
    this.status = status;
    this.code = code;
  }
}

async function request<T>(
  path: string,
  options: RequestInit = {},
  token?: string | null
): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(options.headers as Record<string, string> | undefined),
  };
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  const res = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers,
  });

  if (!res.ok) {
    let message = `Request failed (${res.status})`;
    let code = "API_ERROR";
    try {
      const body = await res.json();
      if (body?.error?.message) {
        message = body.error.message;
        code = body.error.code || code;
      } else if (typeof body?.detail === "string") {
        message = body.detail;
      } else if (Array.isArray(body?.detail) && body.detail[0]?.msg) {
        message = body.detail[0].msg;
      }
    } catch {
      // keep default message
    }
    throw new ApiError(message, res.status, code);
  }
  return res.json() as Promise<T>;
}

export const api = {
  baseUrl: API_BASE,

  signup(payload: {
    email: string;
    password: string;
    name: string;
    diet: DietType;
    allergens: string[];
    city: string;
    budget: number | null;
    delivery_address: { address: string; label?: string };
  }) {
    return request<{ token: string; user: UserProfile }>("/api/auth/signup", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  login(email: string, password: string) {
    return request<{ token: string; user: UserProfile }>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ email, password }),
    });
  },

  getProfile(token: string) {
    return request<UserProfile>("/api/profile", {}, token);
  },

  updateProfile(
    token: string,
    payload: {
      name?: string;
      diet?: DietType;
      allergens?: string[];
      city?: string;
      budget?: number | null;
      clear_budget?: boolean;
      delivery_address?: { address: string; latitude?: number | null; longitude?: number | null };
    }
  ) {
    return request<UserProfile>(
      "/api/profile",
      { method: "PATCH", body: JSON.stringify(payload) },
      token
    );
  },

  searchRestaurants(
    token: string,
    params: {
      query?: string;
      cuisine?: string;
      jain_only?: boolean;
      max_price?: string;
      max_spice?: string;
      max_eta?: string;
      include_closed?: boolean;
    }
  ) {
    const qs = new URLSearchParams();
    if (params.query?.trim()) qs.set("query", params.query.trim());
    if (params.cuisine?.trim()) qs.set("cuisine", params.cuisine.trim());
    if (params.jain_only) qs.set("jain_only", "true");
    if (params.max_price?.trim()) qs.set("max_price", params.max_price.trim());
    if (params.max_spice?.trim()) qs.set("max_spice", params.max_spice.trim());
    if (params.max_eta?.trim()) qs.set("max_eta", params.max_eta.trim());
    if (params.include_closed) qs.set("include_closed", "true");
    qs.set("limit", "50");
    return request<{ city: string; count: number; restaurants: RestaurantSummary[] }>(
      `/api/restaurants?${qs.toString()}`,
      {},
      token
    );
  },

  getMenu(token: string, restaurantId: string, safeOnly: boolean, jainOnly: boolean) {
    const qs = new URLSearchParams({
      safe_only: String(safeOnly),
      jain_only: String(jainOnly),
    });
    return request<MenuResponse>(
      `/api/restaurants/${encodeURIComponent(restaurantId)}/menu?${qs.toString()}`,
      {},
      token
    );
  },

  getCart(token: string) {
    return request<CartResponse>("/api/cart", {}, token);
  },

  addToCart(token: string, dishId: string, quantity = 1, jainOnly = false) {
    return request<CartResponse>(
      "/api/cart/items",
      {
        method: "POST",
        body: JSON.stringify({ dish_id: dishId, quantity, jain_only: jainOnly }),
      },
      token
    );
  },

  updateCartItem(token: string, dishId: string, quantity: number) {
    return request<CartResponse>(
      `/api/cart/items/${encodeURIComponent(dishId)}`,
      { method: "PATCH", body: JSON.stringify({ quantity }) },
      token
    );
  },

  removeFromCart(token: string, dishId: string) {
    return request<CartResponse>(
      `/api/cart/items/${encodeURIComponent(dishId)}`,
      { method: "DELETE" },
      token
    );
  },

  clearCart(token: string) {
    return request<CartResponse>("/api/cart", { method: "DELETE" }, token);
  },

  previewOrder(token: string) {
    return request<PreviewOrderResponse>("/api/orders/preview", { method: "POST" }, token);
  },

  acknowledgeHighValue(token: string, confirmationId: string) {
    return request<{ confirmation_id: string; high_value_acknowledged: boolean }>(
      `/api/orders/${encodeURIComponent(confirmationId)}/acknowledge`,
      { method: "POST" },
      token
    );
  },

  placeOrder(token: string, confirmationId: string) {
    return request<OrderResponse>(
      "/api/orders",
      { method: "POST", body: JSON.stringify({ confirmation_id: confirmationId }) },
      token
    );
  },

  listOrders(token: string) {
    return request<{ orders: OrderResponse[] }>("/api/orders", {}, token);
  },

  cancelOrder(token: string, orderId: string) {
    return request<OrderResponse>(
      `/api/orders/${encodeURIComponent(orderId)}/cancel`,
      { method: "POST" },
      token
    );
  },

  getAiSettings(token: string) {
    return request<AiSettings>("/api/ai-settings", {}, token);
  },

  saveGeminiKey(token: string, apiKey: string) {
    return request<AiSettings>(
      "/api/ai-settings/gemini-key",
      { method: "PUT", body: JSON.stringify({ api_key: apiKey }) },
      token
    );
  },

  deleteGeminiKey(token: string) {
    return request<AiSettings>(
      "/api/ai-settings/gemini-key",
      { method: "DELETE" },
      token
    );
  },

  listConversations(token: string) {
    return request<{ conversations: ConversationSummary[] }>("/api/conversations", {}, token);
  },

  createConversation(token: string, payload: { title?: string; memory_scope?: MemoryScope } = {}) {
    return request<ConversationSummary>(
      "/api/conversations",
      { method: "POST", body: JSON.stringify(payload) },
      token
    );
  },

  getConversation(token: string, conversationId: string) {
    return request<ConversationDetail>(
      `/api/conversations/${encodeURIComponent(conversationId)}`,
      {},
      token
    );
  },

  updateConversation(
    token: string,
    conversationId: string,
    payload: { title?: string; memory_scope?: MemoryScope }
  ) {
    return request<ConversationSummary>(
      `/api/conversations/${encodeURIComponent(conversationId)}`,
      { method: "PATCH", body: JSON.stringify(payload) },
      token
    );
  },

  deleteConversation(token: string, conversationId: string) {
    return request<{ deleted: boolean; conversation_id: string }>(
      `/api/conversations/${encodeURIComponent(conversationId)}`,
      { method: "DELETE" },
      token
    );
  },

  listMemories(token: string) {
    return request<{ memories: UserMemoryItem[] }>("/api/memories", {}, token);
  },

  deleteMemory(token: string, memoryId: string) {
    return request<{ deleted: boolean }>(
      `/api/memories/${encodeURIComponent(memoryId)}`,
      { method: "DELETE" },
      token
    );
  },

  clearMemories(token: string) {
    return request<{ deleted_count: number }>("/api/memories", { method: "DELETE" }, token);
  },
};

export interface OrderStatusPushEvent {
  event_id: string;
  order_id: string;
  old_status: string | null;
  new_status: string;
  message: string;
  timestamp: string;
  is_terminal: boolean;
}

export async function streamOrderStatus(
  token: string,
  orderId: string,
  onEvent: (ev: OrderStatusPushEvent) => void,
  options: { signal?: AbortSignal; lastEventId?: string | null } = {}
): Promise<void> {
  const headers: Record<string, string> = {
    Authorization: `Bearer ${token}`,
  };
  if (options.lastEventId) {
    headers["Last-Event-ID"] = options.lastEventId;
  }

  const res = await fetch(
    `${API_BASE}/api/orders/${encodeURIComponent(orderId)}/stream`,
    { headers, signal: options.signal }
  );
  if (!res.ok || !res.body) {
    throw new ApiError(`Order stream failed (${res.status})`, res.status, "ORDER_STREAM_ERROR");
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    const blocks = buffer.split("\n\n");
    buffer = blocks.pop() ?? "";

    for (const block of blocks) {
      if (!block.trim()) continue;
      let eventName = "message";
      let dataLine = "";
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) eventName = line.slice(6).trim();
        else if (line.startsWith("data:")) dataLine += line.slice(5).trim();
      }
      if (eventName === "order_status" && dataLine) {
        onEvent(JSON.parse(dataLine) as OrderStatusPushEvent);
      }
    }
  }
}

export interface ChatStreamHandlers {
  onConversation?: (conversationId: string) => void;
  onToolStart?: (toolName: string, input: Record<string, unknown>, callId?: string) => void;
  onToolEnd?: (record: ToolCallRecord) => void;
  onToken?: (delta: string) => void;
  onCart?: (cart: CartResponse) => void;
  onDone?: (payload: {
    conversation_id: string;
    title?: string;
    memory_scope?: MemoryScope;
    effective_memory_scope?: MemoryScope;
    reply: string;
    tool_calls: ToolCallRecord[];
    latency_ms: number;
  }) => void;
  onError?: (code: string, message: string) => void;
}

export async function streamChatMessage(
  token: string,
  message: string,
  conversationId: string | null,
  handlers: ChatStreamHandlers
): Promise<void> {
  const res = await fetch(`${API_BASE}/api/chat`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${token}`,
    },
    body: JSON.stringify({
      message,
      conversation_id: conversationId,
      stream: true,
    }),
  });

  if (!res.ok || !res.body) {
    let detail = `Chat request failed (${res.status})`;
    try {
      const body = await res.json();
      detail = body?.detail || body?.error?.message || detail;
    } catch {
      // ignore
    }
    throw new ApiError(detail, res.status, res.status === 503 ? "MISSING_API_KEY" : "CHAT_ERROR");
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    const blocks = buffer.split("\n\n");
    buffer = blocks.pop() ?? "";

    for (const block of blocks) {
      if (!block.trim()) continue;
      let eventName = "message";
      let dataLine = "";
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) eventName = line.slice(6).trim();
        else if (line.startsWith("data:")) dataLine += line.slice(5).trim();
      }
      if (!dataLine) continue;
      const data = JSON.parse(dataLine);

      if (eventName === "conversation") handlers.onConversation?.(data.conversation_id);
      else if (eventName === "tool_start") handlers.onToolStart?.(data.tool_name, data.input, data.call_id);
      else if (eventName === "tool_end") handlers.onToolEnd?.(data as ToolCallRecord);
      else if (eventName === "token") handlers.onToken?.(data.text);
      else if (eventName === "cart") handlers.onCart?.(data as CartResponse);
      else if (eventName === "done") handlers.onDone?.(data);
      else if (eventName === "error") handlers.onError?.(data.code, data.message);
    }
  }
}
