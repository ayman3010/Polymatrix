import { clearSession, refreshAccessToken } from "@/lib/authSession";

async function safeJson(res: Response) {
  const text = await res.text();
  try {
    return text ? JSON.parse(text) : null;
  } catch {
    return text;
  }
}

async function fetchJson(path: string, opts: RequestInit = {}) {
  let res = await fetch(path, { credentials: "include", ...opts });
  const headers = new Headers(opts.headers);
  if (res.status === 401 && headers.has("Authorization")) {
    // The access token lasts 24 h: get a new one from the refresh token and send the request again.
    // A network or server error in the refresh throws here and keeps the session.
    const token = await refreshAccessToken();
    if (!token) {
      clearSession();
    } else {
      headers.set("Authorization", `Bearer ${token}`);
      res = await fetch(path, { credentials: "include", ...opts, headers });
      if (res.status === 401) clearSession();
    }
  }
  if (!res.ok) {
    const body = await res.text();
    throw new Error(`${res.status}: ${body || res.statusText}`);
  }
  return safeJson(res);
}

function favoriteRequest(path: string, method: string, body?: unknown) {
  const token = localStorage.getItem("access_token");
  if (!token) throw new Error("Not authenticated");
  return fetchJson(`/api/favorite-traders${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${token}`,
      ...(body ? { "Content-Type": "application/json" } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
  });
}

export interface CreateBotRequest {
  strat_name: string;
  /** A paper twin made with its live bot: the live bot's id. The two bots are linked at once. */
  twin_of?: string;
  coin?: string;
  interval?: string;
  low_bound?: number;
  high_bound?: number;
  cutoff_interval?: number;
  price_increase?: number;
  trigger_decrease?: number;
  trigger_price?: number;
  order_size_usdc?: number;
  monitor_interval?: number;
  stop_loss?: number | null;
  acceleration_horizon_seconds?: number;
  min_acceleration_cents_per_s2?: number | null;
  parameters?: Record<string, number | null>;
  live_trading?: boolean;
  /** The bot's own name; empty shows the template name. */
  name?: string;
}

export interface BotPnlHistory {
  time_basis: "settled_at";
  // pnl = trading + fees + rebates; fees <= 0 and rebates >= 0 (paper fills only).
  points: { at: string; pnl: number; trading: number; fees: number; rebates: number; estimated: boolean }[];
  // Stretches the bot was running. stopped_at is null while that stretch is still open.
  runs?: { started_at: string; stopped_at: string | null }[];
  history_has_estimated_times: boolean;
}

// Live P&L of the user's bots (GET /api/bots/live-pnl): realized (settled) + unrealized (open fills at the market).
export interface BotLivePnl {
  realized: number;
  unrealized: number;
  total: number;
  unrealized_mid: number;
  exit_fee: number;
  open_cost: number;
  open_fills: number;
  on_book: number;
  resolved: number;
  pending: number;
  unmarked: number;
}

export interface BotsLivePnl {
  as_of: string;
  feeds: { book_connected: boolean; book_age_s: number | null; chainlink_age_s: number | null; tokens: number };
  bots: Record<string, BotLivePnl>;
}

// Totals on a bot's fills settled in one leaderboard range (GET /api/bots, field "ranges").
export interface StoredCredentials {
  stored: boolean;
  funder_address?: string | null;
  signature_type?: number | null;
  wallet_type?: string | null;
  // Whether each secret holds a value; the values are never sent.
  private_key_set?: boolean;
  api_key_set?: boolean;
  api_secret_set?: boolean;
  api_passphrase_set?: boolean;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface PerfTimes {
  n: number;
  p50: number | null;
  p90: number | null;
  max: number | null;
}

export interface PerfHour {
  hour: string;
  buckets: number;
  stale_ask: { n: number; sent: number; p50: number | null; p90: number | null; p99: number | null; max: number | null };
  closes: number;
  codes: Record<string, number>;
  seconds_without_data: number;
  market_seconds_without_data: number;
  error_lines: number;
  // Loop pauses: the longest wake delay of the monitor's 1 s probe, the median 5-minute p99, pauses of 50 ms+.
  loop: { max: number; p99: number | null; pauses: number } | null;
  order_ms: PerfTimes;
  clob_check_ms: PerfTimes;
  // Taker POST roundtrip (post to HTTP answer), for all orders, fills and kills.
  hold_ms: { all: PerfTimes; fill: PerfTimes; kill: PerfTimes };
  latency?: {
    post_count: number;
    traced_count: number;
    failed_count: number;
    fill_notice_count: number;
    stream_states: Record<string, number>;
    stages: Record<string, PerfTimes>;
  };
  monitor_cpu_pct: number | null;
  box_cpu_pct: number | null;
  box_steal_pct: number | null;
}

export interface PerfSnapshot {
  bucket_end: string;
  monitor?: { cpu_pct: number | null; memory_mb: number | null; restarts: number; active: string | null; started: string | null };
  box?: { cpu_pct: number | null; steal_pct: number | null; load1: number | null };
  deploy?: { commit: string | null; committed: string | null };
}

export interface ScorecardRow {
  bot_key: string;
  day: string;
  kind: "app" | "probe" | "wallet" | "other";
  name: string;
  fills: number;
  staked: number | null;
  settled_pnl: number | null;
  rebate: number | null;
  open_cost: number | null;
  open_value: number | null;
  markout_mean: number | null;
  markout_se: number | null;
  markout_n: number | null;
  markout_horizon: string | null;
  fills_today: number | null;
  day_cap: number | null;
  paused: boolean | null;
  pause_reason: string | null;
  wallet_staked: number | null;
  wallet_pnl: number | null;
  gap_staked: number | null;
  gap_pnl: number | null;
  flag: string | null;
}

export interface ProbeRow {
  mode: string;
  unit: string;
  unit_state: string;
  units_active: number;
  units_total: number;
  orders: number;
  fills: number;
  open_bids: number;
  open_usd: number | null;
  held_usd: number | null;
  lost_usd: number | null;
  won_usd: number | null;
  settled_pnl: number | null;
  stop_usd: number | null;
  budget_left: number | null;
  stopped: string | null;
  last_log_at: string | null;
  updated_at: string;
}

export interface Probe {
  name: string;
  label: string;
  family: string;
  live: ProbeRow | null;
  twin: ProbeRow | null;
}

export interface ProbeOrder {
  order_id: string;
  posted_at: string;
  slug: string | null;
  market: string | null;
  outcome: string | null;
  price: number | null;
  shares: number | null;
  usd: number | null;
  status: "filled" | "missed" | "open";
  end_reason: string | null;
  filled_at: string | null;
  fill_shares: number | null;
  cost: number | null;
  payout: number | null;
  pnl: number | null;
  settled_at: string | null;
}

export interface PerfReport {
  latest: PerfSnapshot | null;
  hours: PerfHour[];
  targets: Record<string, [number, number]>;
}

export interface BotRangeStats {
  trades: number;
  wins: number;
  losses: number;
  // Net of paper fees and rebates; null when the bot has no settled fill in the range.
  pnl: number | null;
  cost: number | null;
  fees: number | null;
  rebates: number | null;
  roi_pct: number | null;
}

// t-test of edge per $ = 0 on settled markets that end after the bot's start (one sample per market).
export interface BotEdgeTest {
  n: number;
  n_needed: number | null;
  target_edge: number;
  trials: number;
  mean: number | null;
  sd: number | null;
  t: number | null;
  // Probabilistic Sharpe z against the best of `trials` zero-edge bots (deflated Sharpe ratio).
  deflated_t: number | null;
  deflated_p: number | null;
  // Sample sd of the daily log return ln(1 + day P&L / USDC deployed that day), over vol_days UTC days.
  daily_vol?: number | null;
  daily_mean_log?: number | null;
  vol_days?: number;
  since_basis: "activated_at" | "create_dt";
  since: string;
}

// GET /api/bots/<id>/analysis: every stat on one bot's fills (server/_services/bot_analysis.py).
export interface BotAnalysisGroup {
  key: string | number;
  label?: string;
  fills: number;
  wins: number;
  win_rate: number;
  avg_price: number | null;
  pnl: number;
  cost: number;
  roi: number | null;
}

export interface BotAnalysisBucket {
  key: number;
  pnl: number;
  cost: number;
  markets: number;
  wins: number;
}

export interface BotAnalysis {
  scope: "all" | "run";
  since: string | null;
  summary: {
    fills: number; settled_fills: number; open_fills: number; open_cost: number; markets: number; live_fills: number;
    pnl: number; cost: number; roi: number | null; fees: number; rebates: number; pnl_before_fees: number;
    win_rate: number | null; fill_win_rate: number | null; avg_win: number | null; avg_loss: number | null;
    largest_win: number | null; largest_loss: number | null; payoff_ratio: number | null; profit_factor: number | null;
    expectancy: number | null; avg_cost_per_market: number | null; avg_price: number | null; median_price: number | null;
    breakeven_win_rate: number | null; edge_per_dollar: number | null; sd_per_dollar: number | null;
    t: number | null; deflated_t: number | null; deflated_p: number | null; n_needed: number | null; trials: number;
    daily_vol: number | null; daily_mean_log: number | null; vol_days: number; annual_vol: number | null;
    sharpe_per_market: number | null; sortino_per_market: number | null; skew: number | null; excess_kurtosis: number | null;
    var_95: number | null; cvar_95: number | null; kelly: number | null;
    max_drawdown: number; max_drawdown_markets: number; recovery_factor: number | null;
    longest_win_streak: number; longest_loss_streak: number; current_streak: number;
    first_settled: string | null; last_settled: string | null; days: number | null;
    markets_per_day: number | null; pnl_per_day: number | null; cost_per_day: number | null;
    avg_seconds_before_end: number | null;
  };
  equity: { at: string; pnl: number; drawdown: number }[];
  daily: { day: string; pnl: number; cost: number; markets: number; wins: number; cum_pnl: number }[];
  by_hour: BotAnalysisBucket[];
  by_weekday: BotAnalysisBucket[];
  by_price: BotAnalysisGroup[];
  by_entry: BotAnalysisGroup[];
  by_outcome: BotAnalysisGroup[];
  by_liquidity: BotAnalysisGroup[];
  by_series: BotAnalysisGroup[];
  by_mode: BotAnalysisGroup[];
  return_hist: { from: number; to: number; count: number }[];
  recent_markets: { slug: string; settled: string | null; pnl: number; cost: number; ret: number | null; fills: number }[];
}

export type BotTradeKind = "all" | "trade" | "miss";

export interface BotExecution {
  decision_source?: string | null;
  decision_horizon_source?: string | null;
  fill_quote_source?: string | null;
  post_fill_source?: string | null;
  decision_quote_age_ms?: number | null;
  decision_horizon_quote_age_ms?: number | null;
  post_fill_quote_age_ms?: number | null;
  decision_mid: number | null;
  decision_at: string | null;
  decision_target_at?: string | null;
  decision_horizon_mid: number | null;
  decision_horizon_at: string | null;
  decision_horizon_target_at?: string | null;
  benchmark_shares: number | null;
  filled_shares: number | null;
  residual_shares: number | null;
  fill_price: number | null;
  fill_mid: number | null;
  fill_at: string | null;
  fill_time_source: string | null;
  post_fill_mid: number | null;
  post_fill_at: string | null;
  post_fill_target_at?: string | null;
  net_fees: number | null;
  slippage_c: number | null;
  filled_slippage: number | null;
  missed_cost: number | null;
  shortfall: number | null;
  effective_spread_c: number | null;
  markout_c: number | null;
  realized_spread_c: number | null;
  missing: string[];
  quantity_basis: string | null;
}

export interface BotExecutionSummary {
  horizon_s: number;
  sent_orders: number;
  with_fill: number;
  benchmark_orders: number;
  benchmark_shares: number | null;
  filled_benchmark_shares: number | null;
  benchmark_fill_rate: number | null;
  fee_orders: number;
  net_fees: number | null;
  slippage_orders: number;
  slippage_shares: number | null;
  filled_slippage: number | null;
  avg_slippage_c: number | null;
  missed_orders: number;
  missed_cost: number | null;
  avg_missed_cost: number | null;
  shortfall_orders: number;
  shortfall: number | null;
  avg_shortfall: number | null;
  markout_orders: number;
  markout_shares: number | null;
  markout_c: number | null;
}

export interface BotTradeEvent {
  execution?: BotExecution;
  kind: "trade" | "miss";
  reason: string | null;
  at: string | null;
  market_slug: string | null;
  side: string | null;
  mode: string | null;
  price: number | null;
  shares: number | null;
  cost: number | null;
  pnl: number | null;
  liquidity: string | null;
  fair?: number | null;
  limit?: number | null;
  ask?: number | null;
  gap?: number | null;
  seconds_left?: number | null;
  l_ms?: number | null;
  hold_ms?: number | null;
  ask_age_ms?: number | null;
  book_events?: number | null;
  stake?: number | null;
  attempt?: number;
}

export interface BotTrades {
  scope: "all" | "run";
  summary: {
    decisions: number;
    sent: number;
    sent_filled: number;
    fill_rate: number | null;
    retries?: number;
    retries_filled?: number;
    trades: number;
    misses: number;
    reasons: { reason: string; count: number }[];
    has_decision_log: boolean;
    execution?: BotExecutionSummary & { by_mode: (BotExecutionSummary & { mode: string })[] };
  };
  events: BotTradeEvent[];
}

export const apiClient = {
  // Trader endpoints
  getTraderLeaderboard: (params?: {
    period?: string;
    orderBy?: string;
    category?: string;
    limit?: number;
    offset?: number;
  }) => {
    const qs = new URLSearchParams();
    if (params?.period) qs.set("period", params.period);
    if (params?.orderBy) qs.set("orderBy", params.orderBy);
    if (params?.category) qs.set("category", params.category);
    if (params?.limit != null) qs.set("limit", String(params.limit));
    if (params?.offset != null) qs.set("offset", String(params.offset));
    const query = qs.toString();
    return fetchJson(`/api/traders/leaderboard${query ? `?${query}` : ""}`);
  },
  getUpDownLeaders: (params?: {
    window?: string;
    frame?: string;
    minMarkets?: number;
    minPerDay?: number;
    sort?: string;
    limit?: number;
    refresh?: boolean;
  }) => {
    const qs = new URLSearchParams();
    if (params?.window) qs.set("window", params.window);
    if (params?.frame) qs.set("frame", params.frame);
    if (params?.minMarkets != null) qs.set("minMarkets", String(params.minMarkets));
    if (params?.minPerDay != null) qs.set("minPerDay", String(params.minPerDay));
    if (params?.sort) qs.set("sort", params.sort);
    if (params?.limit != null) qs.set("limit", String(params.limit));
    if (params?.refresh) qs.set("refresh", "1");
    const query = qs.toString();
    return fetchJson(`/api/traders/updown-leaders${query ? `?${query}` : ""}`);
  },
  getTrader: (traderId: string) => fetchJson(`/api/traders/${traderId}`),
  getTraderProfile: (traderId: string) => fetchJson(`/api/traders/${encodeURIComponent(traderId)}/profile`),
  getPublicProfile: (traderId: string) =>
    fetchJson(`/api/traders/${encodeURIComponent(traderId)}/public-profile`),
  getTraderStats: (traderId: string, version?: number) =>
    fetchJson(`/api/traders/${encodeURIComponent(traderId)}/stats${version ? `?version=${version}` : ""}`),
  getTraderPnl: (traderId: string, range: string) =>
    fetchJson(`/api/traders/${encodeURIComponent(traderId)}/pnl?range=${encodeURIComponent(range)}`),
  getTraderActivityChart: (traderId: string) =>
    fetchJson(`/api/traders/${encodeURIComponent(traderId)}/activity-chart`),
  getTraderPerformance: (traderId: string) =>
    fetchJson(`/api/traders/${encodeURIComponent(traderId)}/performance`),
  getTradersNetPnl: (wallets: string[]) =>
    fetchJson(`/api/traders/net-pnl?wallets=${encodeURIComponent(wallets.join(","))}`),
  getTraderPnlBreakdown: (traderId: string) =>
    fetchJson(`/api/traders/${encodeURIComponent(traderId)}/pnl-breakdown`),
  getTraderTakerRebate: (traderId: string) =>
    fetchJson(`/api/traders/${encodeURIComponent(traderId)}/taker-rebate`),
  getTraderFingerprint: (traderId: string) =>
    fetchJson(`/api/traders/${encodeURIComponent(traderId)}/fingerprint`),
  getClosedPositionsPage: (traderId: string, params: { offset: number; search: string; pnl: string; sort: string; direction: string }) => {
    const qs = new URLSearchParams(Object.entries(params).map(([key, value]) => [key, String(value)]));
    return fetchJson(`/api/traders/${encodeURIComponent(traderId)}/closed-positions?${qs}`);
  },
  getTraderPositions: (traderId: string, status?: string) =>
    fetchJson(`/api/traders/${traderId}/positions${status ? `?status=${status}` : ""}`),
  getTraderBalance: (walletAddress: string) =>
    fetchJson(`/api/traders/${encodeURIComponent(walletAddress)}/balance`),

  getTraderActivity: (traderId: string, params?: { limit?: number; offset?: number; type?: string[] }) => {
    const qs: string[] = [];
    if (params?.limit) qs.push(`limit=${params.limit}`);
    if (params?.offset) qs.push(`offset=${params.offset}`);
    if (params?.type) params.type.forEach(t => qs.push(`type=${encodeURIComponent(t)}`));
    return fetchJson(`/api/traders/${traderId}/activity${qs.length ? `?${qs.join("&")}` : ""}`);
  },

  downloadTraderTrades: async (traderId: string, filename = "trades.csv") => {
    const res = await fetch(`/api/traders/${encodeURIComponent(traderId)}/trades.csv`, {
      credentials: "include",
    });
    if (!res.ok) {
      throw new Error(`${res.status}: ${await res.text()}`);
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    // Let the browser begin the download before releasing the object URL.
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  },

  getTraderTransactions: (walletAddress: string, params?: { limit?: number }) => {
    const qs: string[] = [];
    if (params?.limit) qs.push(`limit=${params.limit}`);
    return fetchJson(`/api/traders/${encodeURIComponent(walletAddress)}/transactions${qs.length ? `?${qs.join("&")}` : ""}`);
  },
  searchTraderReplayMarkets: (traderId: string, query: string) =>
    fetchJson(`/api/traders/${encodeURIComponent(traderId)}/replay/markets?q=${encodeURIComponent(query)}`),
  getTraderMarketReplay: (traderId: string, slug: string) =>
    fetchJson(`/api/traders/${encodeURIComponent(traderId)}/replay?slug=${encodeURIComponent(slug)}`),
  getTraderMarketReplayBook: (traderId: string, slug: string, ts: number, outcome: string) =>
    fetchJson(`/api/traders/${encodeURIComponent(traderId)}/replay/book?slug=${encodeURIComponent(slug)}&ts=${ts}&outcome=${encodeURIComponent(outcome)}`),

  // Market endpoints
  getMarketBook: (marketId: string) => fetchJson(`/api/markets/${marketId}/book`),
  getCryptoHistory: () => fetchJson("/api/markets/history"),
  getCryptoHistoryMarkets: (coin: string, frame: string, day: string) =>
    fetchJson(`/api/markets/history/markets?coin=${encodeURIComponent(coin)}&frame=${encodeURIComponent(frame)}&day=${encodeURIComponent(day)}`),
  getCryptoHistoryChart: (slug: string) =>
    fetchJson(`/api/markets/history/chart?slug=${encodeURIComponent(slug)}`),
  getMarketPrice: (marketId: string, side?: string) => {
    const qs = side ? `?side=${encodeURIComponent(side.toUpperCase())}` : "";
    return fetchJson(`/api/markets/${marketId}/price${qs}`);
  },
  getMarketHolders: (marketId: string, params?: { limit?: number; minBalance?: number }) => {
    const qs: string[] = [];
    if (params?.limit) qs.push(`limit=${params.limit}`);
    if (params?.minBalance) qs.push(`minBalance=${params.minBalance}`);
    return fetchJson(`/api/markets/${marketId}/holders${qs.length ? `?${qs.join("&")}` : ""}`);
  },
  getMarketPricesHistory: (marketId: string, params?: { start_ts?: number; end_ts?: number; interval?: string; fidelity?: string }) => {
    const qs: string[] = [];
    if (params?.start_ts) qs.push(`start_ts=${params.start_ts}`);
    if (params?.end_ts) qs.push(`end_ts=${params.end_ts}`);
    if (params?.interval) qs.push(`interval=${params.interval}`);
    if (params?.fidelity) qs.push(`fidelity=${params.fidelity}`);
    return fetchJson(`/api/markets/${marketId}/prices-history${qs.length ? `?${qs.join("&")}` : ""}`);
  },

  // Events
  getEvents: (q?: string) => fetchJson(`/api/events/fetch${q ? `?q=${encodeURIComponent(q)}` : ""}`),

  getMacroDashboard: () => fetchJson(`/api/events/macro`),

  getFedOutlook: () => fetchJson(`/api/events/fed/outlook`),

  getFedNews: () => fetchJson(`/api/events/fed/news`),

  // Search
  publicSearch: (query: string, params?: { page?: number; limit_per_type?: number; events_status?: string; search_tags?: boolean; search_profiles?: boolean; keep_closed_markets?: number }) => {
    const searchParams = new URLSearchParams({ q: query });
    if (params?.page) searchParams.append("page", params.page.toString());
    if (params?.limit_per_type) searchParams.append("limit_per_type", params.limit_per_type.toString());
    if (params?.events_status) searchParams.append("events_status", params.events_status);
    if (params?.search_tags !== undefined) searchParams.append("search_tags", params.search_tags.toString());
    if (params?.search_profiles !== undefined) searchParams.append("search_profiles", params.search_profiles.toString());
    if (params?.keep_closed_markets !== undefined) searchParams.append("keep_closed_markets", params.keep_closed_markets.toString());
    return fetchJson(`/api/events/search?${searchParams.toString()}`);
  },

  // Auth endpoints
  register: (data: {
    email: string;
    password: string;
    wallet_address: string;
    message?: string;
    signature?: string;
    credentials?: {
      private_key: string;
      funder_address?: string;
      signature_type?: number;
    };
    username?: string;
  }) =>
    fetchJson(`/api/auth/register`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
    }),

  login: (data: {
    email: string;
    password: string;
  }) =>
    fetchJson(`/api/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
    }),

  getCurrentUser: (token: string) =>
    fetchJson(`/api/auth/me`, {
      method: "GET",
      headers: {
        "Authorization": `Bearer ${token}`,
      },
    }),

  // What the account has stored (never the key itself).
  getCredentials: (): Promise<StoredCredentials> => {
    const token = localStorage.getItem("access_token");
    if (!token) {
      throw new Error("Not authenticated");
    }
    return fetchJson(`/api/auth/credentials`, {
      method: "GET",
      headers: { "Authorization": `Bearer ${token}` },
    });
  },

  // Only the fields given change; an empty secret keeps the stored one.
  updateCredentials: (data: { credentials: Record<string, string | number> }) => {
    const token = localStorage.getItem("access_token");
    if (!token) {
      throw new Error("Not authenticated");
    }
    return fetchJson(`/api/auth/credentials`, {
      method: "PUT",
      headers: {
        "Content-Type": "application/json",
        "Authorization": `Bearer ${token}`,
      },
      body: JSON.stringify(data),
    });
  },

  // Future orders endpoints
  createFutureOrder: (data: {
    token_id: string;
    side: "BUY" | "SELL";
    trigger_price: number;
    order_size_usdc: number;
    condition_id?: string;
    market_slug?: string;
    market_title?: string;
    outcome?: "Yes" | "No";
    trigger_condition?: "above" | "below";
    order_type?: "market" | "limit";
    limit_price?: number;
    expires_at?: string;
  }) => {
    const token = localStorage.getItem("access_token");
    if (!token) {
      throw new Error("Not authenticated. Please log in.");
    }
    return fetchJson(`/api/future-orders`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Authorization": `Bearer ${token}`,
      },
      body: JSON.stringify(data),
    }).catch((error) => {
      // Re-throw with better error message for 401
      const errorMessage = error.message || "";
      if (errorMessage.includes("401") || errorMessage.includes("Unauthorized") || errorMessage.includes("User not authenticated")) {
        throw new Error("Authentication failed. Please log in again.");
      }
      throw error;
    });
  },

  getFutureOrders: (params?: { status?: string; is_active?: boolean }) => {
    const token = localStorage.getItem("access_token");
    if (!token) {
      throw new Error("Not authenticated");
    }
    const qs: string[] = [];
    if (params?.status) qs.push(`status=${encodeURIComponent(params.status)}`);
    if (params?.is_active !== undefined) qs.push(`is_active=${params.is_active}`);
    return fetchJson(`/api/future-orders${qs.length ? `?${qs.join("&")}` : ""}`, {
      headers: {
        "Authorization": `Bearer ${token}`,
      },
    });
  },

  cancelFutureOrder: (orderId: string) => {
    const token = localStorage.getItem("access_token");
    if (!token) {
      throw new Error("Not authenticated");
    }
    return fetchJson(`/api/future-orders/${orderId}`, {
      method: "DELETE",
      headers: {
        "Authorization": `Bearer ${token}`,
      },
    });
  },

  updateFutureOrder: (
    orderId: string,
    data: { trigger_price?: number; order_size_usdc?: number }
  ) => {
    const token = localStorage.getItem("access_token");
    if (!token) {
      throw new Error("Not authenticated");
    }
    return fetchJson(`/api/future-orders/${orderId}`, {
      method: "PATCH",
      headers: {
        "Content-Type": "application/json",
        "Authorization": `Bearer ${token}`,
      },
      body: JSON.stringify(data),
    });
  },

  // Favorite traders
  getFavoriteTraders: () => favoriteRequest("", "GET"),
  addFavoriteTrader: (t: { wallet: string; name: string; avatar: string | null }) =>
    favoriteRequest(`/${t.wallet}`, "PUT", { name: t.name, avatar: t.avatar }),
  removeFavoriteTrader: (wallet: string) => favoriteRequest(`/${wallet}`, "DELETE"),

  // Strategy templates
  getStrategies: () => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson("/api/strategies", {
      headers: { "Authorization": `Bearer ${token}` },
    });
  },

  deleteStrategy: (stratId: string) => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/strategies/${stratId}`, {
      method: "DELETE",
      headers: { "Authorization": `Bearer ${token}` },
    });
  },

  getPerf: (hours = 24): Promise<PerfReport> => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/perf?hours=${hours}`, {
      headers: { Authorization: `Bearer ${token}` },
    });
  },

  getScorecard: (days = 7): Promise<{ days: string[]; rows: ScorecardRow[] }> => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/scorecard?days=${days}`, { cache: "no-store", headers: { Authorization: `Bearer ${token}` } });
  },

  getProbes: (): Promise<{ probes: Probe[] }> => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson("/api/probes", { cache: "no-store", headers: { Authorization: `Bearer ${token}` } });
  },

  getProbeOrders: (name: string, mode: string): Promise<{ orders: ProbeOrder[] }> => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/probes/${encodeURIComponent(name)}/orders?mode=${encodeURIComponent(mode)}`, {
      cache: "no-store",
      headers: { Authorization: `Bearer ${token}` },
    });
  },

  getProbePnl: (name: string): Promise<{ series: Record<string, { t: string; pnl: number }[]> }> => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/probes/${encodeURIComponent(name)}/pnl`, {
      cache: "no-store",
      headers: { Authorization: `Bearer ${token}` },
    });
  },

  // Bot (strategy_instance) endpoints
  getBots: () => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson("/api/bots", {
      cache: "no-store",
      headers: { "Authorization": `Bearer ${token}` },
    });
  },

  getBotsLivePnl: (): Promise<BotsLivePnl> => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/bots/live-pnl`, {
      headers: { Authorization: `Bearer ${token}` },
    });
  },

  getBotPnl: (stratId: string): Promise<BotPnlHistory> => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/bots/${encodeURIComponent(stratId)}/pnl`, {
      headers: { Authorization: `Bearer ${token}` },
    });
  },

  getBotAnalysis: (stratId: string, scope: "all" | "run" = "all"): Promise<BotAnalysis> => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/bots/${encodeURIComponent(stratId)}/analysis?scope=${scope}`, {
      headers: { Authorization: `Bearer ${token}` },
    });
  },

  getBotTrades: (stratId: string, scope: "all" | "run", kind: BotTradeKind, reason: string | null): Promise<BotTrades> => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    const qs = new URLSearchParams({ scope, kind });
    if (reason) qs.set("reason", reason);
    return fetchJson(`/api/bots/${encodeURIComponent(stratId)}/trades?${qs}`, {
      headers: { Authorization: `Bearer ${token}` },
    });
  },

  getBotMarkets: (stratId: string, offset = 0) => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/bots/${stratId}/markets${offset ? `?offset=${offset}` : ""}`, {
      headers: { "Authorization": `Bearer ${token}` },
    });
  },

  searchBotReplayMarkets: (stratId: string, query = "") => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(
      `/api/bots/${encodeURIComponent(stratId)}/replay/markets?q=${encodeURIComponent(query)}`,
      { headers: { Authorization: `Bearer ${token}` } },
    );
  },

  getBotMarketReplay: (stratId: string, slug: string) => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(
      `/api/bots/${encodeURIComponent(stratId)}/replay?slug=${encodeURIComponent(slug)}`,
      { headers: { Authorization: `Bearer ${token}` } },
    );
  },

  getBotMarketReplayBook: (
    stratId: string,
    slug: string,
    ts: number,
    outcome: string,
  ) => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(
      `/api/bots/${encodeURIComponent(stratId)}/replay/book?slug=${encodeURIComponent(slug)}&ts=${ts}&outcome=${encodeURIComponent(outcome)}`,
      { headers: { Authorization: `Bearer ${token}` } },
    );
  },

  createBot: (data: CreateBotRequest) => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson("/api/bots", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Authorization": `Bearer ${token}`,
      },
      body: JSON.stringify(data),
    });
  },

  activateBot: (stratId: string) => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/bots/${stratId}/activate`, {
      method: "PATCH",
      headers: { "Authorization": `Bearer ${token}` },
    });
  },

  /** Rename a bot (empty name: the template name shows) and/or change its settings. */
  updateBot: (stratId: string, body: { name?: string; parameters?: Record<string, number | null> }): Promise<{ success: boolean }> => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/bots/${encodeURIComponent(stratId)}`, {
      method: "PATCH",
      headers: { "Authorization": `Bearer ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  },

  /** Link a live bot and a paper bot as twins (twinId), or unlink them (null). */
  setBotTwin: (stratId: string, twinId: string | null): Promise<{ twin_id: string | null }> => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/bots/${encodeURIComponent(stratId)}/twin`, {
      method: "PATCH",
      headers: { "Authorization": `Bearer ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify({ twin_id: twinId }),
    });
  },

  pinBot: (stratId: string, pinned: boolean): Promise<{ pinned_at: string | null }> => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/bots/${encodeURIComponent(stratId)}/pin`, {
      method: "PATCH",
      headers: { "Authorization": `Bearer ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify({ pinned }),
    });
  },

  archiveBot: (stratId: string, archived: boolean): Promise<{ archived_at: string | null }> => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/bots/${encodeURIComponent(stratId)}/archive`, {
      method: "PATCH",
      headers: { "Authorization": `Bearer ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify({ archived }),
    });
  },

  deactivateBot: (stratId: string) => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/bots/${stratId}/deactivate`, {
      method: "PATCH",
      headers: { "Authorization": `Bearer ${token}` },
    });
  },

  deleteBot: (stratId: string) => {
    const token = localStorage.getItem("access_token");
    if (!token) throw new Error("Not authenticated");
    return fetchJson(`/api/bots/${stratId}`, {
      method: "DELETE",
      headers: { "Authorization": `Bearer ${token}` },
    });
  },
};

export default apiClient;
