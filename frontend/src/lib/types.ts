export type DietType = "veg" | "jain" | "eggetarian" | "nonveg";

export const CITIES = [
  "Bengaluru",
  "Mumbai",
  "Delhi",
  "Hyderabad",
  "Chennai",
  "Pune",
] as const;

export const DIETS: { value: DietType; label: string }[] = [
  { value: "veg", label: "Vegetarian" },
  { value: "jain", label: "Jain (Veg + Jain-friendly)" },
  { value: "eggetarian", label: "Eggetarian (Veg + Egg)" },
  { value: "nonveg", label: "Non-Vegetarian" },
];

export const ALLERGENS = [
  "dairy",
  "egg",
  "gluten",
  "peanut",
  "shellfish",
  "soy",
  "tree_nut",
] as const;

export interface DeliveryAddress {
  address: string;
  latitude: number | null;
  longitude: number | null;
  label?: string;
}

export interface UserProfile {
  user_id: string;
  email: string;
  name: string;
  diet: DietType;
  allergens: string[];
  city: string;
  budget: number | null;
  is_eval?: boolean;
  delivery_address: DeliveryAddress | null;
}

export interface AiSettings {
  provider: "gemini";
  active_key_source: "shared" | "personal" | "none";
  personal_key_configured: boolean;
  shared_key_available: boolean;
}

export type MemoryScope = "all_chats" | "thread_only";

export interface ConversationSummary {
  conversation_id: string;
  title: string;
  title_is_custom: boolean;
  memory_scope: MemoryScope;
  message_count: number;
  last_message_preview: string;
  created_at: string;
  updated_at: string;
}

export interface ConversationDetail extends Omit<ConversationSummary, "message_count" | "last_message_preview"> {
  messages: { role: string; content: string }[];
  meta: Record<string, unknown>;
  tool_events: {
    tool_name: string;
    input: Record<string, unknown>;
    output: unknown;
    latency_ms: number;
    is_error: boolean;
    created_at: string;
  }[];
}

export interface UserMemoryItem {
  id: string;
  category: string;
  memory_value: string;
  source: string;
  updated_at: string;
}

export interface RestaurantSummary {
  id: string;
  name: string;
  city: string;
  cuisine: string;
  rating: number;
  price_band: number;
  open_hours: string;
  is_open: boolean;
  accepting_orders: boolean;
  in_user_city: boolean;
  distance_km: number;
  travel_minutes: number;
  min_eta_minutes: number | null;
  min_matching_price: number | null;
  matching_dish_count: number;
  sample_dishes: {
    id: string;
    name: string;
    price: number;
    spice_level: number;
    veg_type: string;
    jain_friendly: boolean;
    eta_minutes: number;
  }[];
}

export interface DishItem {
  id: string;
  restaurant_id: string;
  name: string;
  veg_type: "veg" | "egg" | "nonveg";
  jain_friendly: boolean;
  spice_level: number;
  allergens: string[];
  price: number;
  prep_minutes: number;
  rating: number;
  eta_minutes: number;
  is_allowed: boolean;
  blocked_reasons: string[];
}

export interface MenuResponse {
  restaurant: {
    id: string;
    name: string;
    city: string;
    cuisine: string;
    rating: number;
    price_band: number;
    open_hours: string;
    is_open: boolean;
    in_user_city: boolean;
    accepting_orders: boolean;
    distance_km: number;
    travel_minutes: number;
  };
  notices: string[];
  allergen_disclaimer: string;
  safe_only: boolean;
  total_dishes: number;
  blocked_by_profile_count: number;
  returned_dishes: number;
  dishes: DishItem[];
}

export interface CartItem {
  dish_id: string;
  name: string;
  veg_type: string;
  jain_friendly: boolean;
  spice_level: number;
  allergens: string[];
  quantity: number;
  unit_price: number;
  line_total: number;
  prep_minutes: number;
}

export interface CartResponse {
  cart_id: string;
  version: number;
  restaurant: {
    id: string;
    name: string;
    city: string;
    cuisine: string;
    is_open: boolean;
    open_hours: string;
    distance_km: number;
    travel_minutes: number;
  } | null;
  items: CartItem[];
  item_count: number;
  total: number;
  eta_minutes: number | null;
  exceeds_high_value_threshold: boolean;
  high_value_threshold: number;
  exceeds_profile_budget: boolean;
  profile_budget: number | null;
  policy_warnings: string[];
}

export interface PreviewOrderResponse {
  confirmation_id: string;
  expires_at: string;
  ttl_seconds: number;
  restaurant: {
    id: string;
    name: string;
    city: string;
    cuisine: string;
  };
  items: {
    dish_id: string;
    name: string;
    quantity: number;
    unit_price: number;
    line_total: number;
    veg_type: string;
    jain_friendly: boolean;
    allergens: string[];
  }[];
  total: number;
  profile_budget?: number | null;
  exceeds_profile_budget?: boolean;
  requires_budget_ack?: boolean;
  profile_budget_warning?: string | null;
  active_budget?: number | null;
  eta_minutes: number;
  delivery_address: {
    address: string;
    city: string;
    latitude: number;
    longitude: number;
  };
  requires_high_value_ack: boolean;
  high_value_threshold: number;
  high_value_warning: string | null;
}

export interface OrderStatusEvent {
  old_status: string | null;
  new_status: string;
  timestamp: string;
}

export interface OrderResponse {
  order_id: string;
  status: "PLACED" | "ACCEPTED" | "PREPARING" | "OUT_FOR_DELIVERY" | "DELIVERED" | "CANCELLED";
  can_cancel: boolean;
  total: number;
  eta_minutes: number;
  restaurant: {
    id: string;
    name: string;
    city: string;
    cuisine: string;
  };
  delivery_address: {
    address: string;
    city: string;
    latitude: number;
    longitude: number;
  };
  items: {
    dish_id: string;
    name: string;
    quantity: number;
    unit_price: number;
    line_total: number;
  }[];
  placed_at: string;
  updated_at: string;
  status_history: OrderStatusEvent[];
}

export interface ToolCallRecord {
  call_id?: string;
  tool_name: string;
  input: Record<string, unknown>;
  output: unknown;
  latency_ms: number;
  is_error: boolean;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  toolCalls?: ToolCallRecord[];
  latencyMs?: number;
  isError?: boolean;
}
