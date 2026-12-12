/**
 * HTTP layer of the panel: one typed method per backend route, the bearer-token interceptor and
 * the TypeScript shapes of the API.
 *
 * Contract with the backend: the interfaces mirror the Pydantic schemas in backend/app/api/*.py
 * (see docs/openapi.json). Keep both sides in step; the panel has no generated client.
 * Every request carries the token from localStorage; any 401 outside /auth/login logs out.
 * Demo (/api/demo/*) answers 404 in production, so `demo` stays null and the demo UI hides.
 */

import { HttpClient, HttpInterceptorFn } from '@angular/common/http';
import { Injectable, inject, signal } from '@angular/core';
import { Router } from '@angular/router';
import { tap } from 'rxjs';
import type { Traffic } from './traffic';

export interface OrderEvent { type: string; source: string; data: Record<string, unknown>; created_at: string; }
export interface NoveltyAction {
  action: 'esperar' | 'reofrecer' | 'devolver' | 'caso_cas' | 'revisar';
  customer_said: string | null; notified_at: string | null; hours_waiting: number | null;
  cas_text: string | null; hint: string;
}
export type CarrierPolicy = 'entrega' | 'ganancia' | 'barata' | string;
export type CarrierConfidence = 'alta' | 'media' | 'baja';
export interface CarrierQuote {
  carrier: string; cost: number | null; p: number | null; level: 'ciudad' | 'departamento' | 'nacional' | 'previo' | string;
  sample: number | null; expected_value: number | null; chosen: boolean; reason: string;
}
export interface CarrierChoice { policy: CarrierPolicy; chosen: string; cheapest: string | null; reason: string; quotes: CarrierQuote[]; }
export interface CarrierRank {
  carrier: string; score: number | null; p: number | null; confidence: CarrierConfidence; sample: number;
  shipped: number; delivered: number; returned: number; in_flight: number;
  effectiveness: number | null; return_rate: number | null; novelty_rate: number | null; novelty_recovery: number | null;
  office_rate: number | null; avg_days_to_deliver: number | null; avg_freight: number | null; cost_per_delivery: number | null;
  verdict: string;
}
export interface CarrierDeptEntry { carrier: string; p: number | null; sample: number; delivered: number; returned: number; confidence: CarrierConfidence; }
export interface CarrierDept { department: string; best: string | null; carriers: CarrierDeptEntry[]; }
export interface CarrierReport {
  days: number; policy: CarrierPolicy; prior: number; synced_at: string | null; notes: string[];
  ranking: CarrierRank[]; by_department: CarrierDept[];
}
export interface CarrierSuggestion { policy: CarrierPolicy; chosen: string | null; reason: string; quotes: CarrierQuote[]; }
export interface Order {
  id: number; shopify_name: string; status: string; status_reason: string | null;
  customer_name: string; phone: string | null; department: string; city: string;
  address1: string; address2: string; quantity: number; total: string; is_test: boolean;
  dropi_order_id: string | null; tracking_code: string | null; carrier: string | null; created_at: string;
  dropi_status?: string | null;
  novelty_action?: NoveltyAction | null;
  carrier_choice?: CarrierChoice | null;
  products?: { title: string; quantity: number }[];
  /** Profitability traffic light; null/undefined = not evaluated yet. */
  traffic?: Traffic | null; traffic_reason?: string; margin?: number | null; expected_profit?: number | null;
}
export interface OrderDetail extends Order { events: OrderEvent[]; }
export interface Summary { counts: Record<string, number>; attention: Order[]; traffic_counts?: Record<string, number>; }
export interface SweepItem { order_id: number; name: string; customer: string; phone: string | null; city: string; status: string; days: number; tracking: string | null; risk?: boolean; }
export interface Sweep {
  at?: string; configured?: boolean; incidents?: SweepItem[]; stalled?: SweepItem[]; at_office?: SweepItem[];
  awaiting_guide_stalled?: SweepItem[]; returning?: SweepItem[]; novelty_unanswered?: SweepItem[];
  missing_in_dropi?: string[]; reminders_sent?: number; wallet?: { balance: number; low: boolean } | null;
}
export type OrderAction = 'confirm' | 'cancel' | 'resend_confirmation';
export interface NoticeTemplate { name: string; body: string; needs_reason: boolean; }
export interface Conversation {
  phone: string; customer_name: string | null; order_id: number | null; order_name: string | null;
  order_status: string | null; order_traffic?: Traffic | null; last_message: string; last_direction: string; last_at: string; unread: number;
}
export interface ChatMessage {
  id: number; order_id: number | null; direction: 'inbound' | 'outbound'; template: string | null;
  body: string; status: string; created_at: string;
}
export interface Thread {
  phone: string; customer_name: string | null; orders: { id: number; name: string; status: string; total: string; traffic?: Traffic | null }[];
  window_open: boolean; window_closes_at: string | null; messages: ChatMessage[];
}

export interface TaskComment { author: string; body: string; created_at: string; }
export interface BoardTask {
  id: number; title: string; description: string; department: string; assignee: string;
  status: string; gate: number; gate_name: string; product: string | null; deliverable: string;
  due_date: string | null; created_by: string; updated_at: string; comments?: TaskComment[];
}
export interface BoardList { counts: Record<string, number>; items: BoardTask[]; }

export type StockLevel = 'ok' | 'watch' | 'risk' | 'critical' | 'out' | 'unknown';
export interface StockVariation { id: number; label: string; stock: number; per_day: number | null; days_left: number | null; runs_out_on: string | null; level: StockLevel; }
export interface StockProduct {
  key: string; name: string; dropi_product_id: number; stock: number | null; pending_units: number;
  market_per_day: number | null; own_per_day: number | null; per_day: number | null; days_left: number | null; runs_out_on: string | null;
  level: StockLevel; level_label: string; action: string; last_restock_at: string | null;
  history: { t: string; stock: number }[]; variations?: StockVariation[];
}
export interface StockReport {
  taken_at: string | null; products: StockProduct[];
  thresholds: { watch_days: number; risk_days: number; critical_days: number; min_units: number };
}

/** Every metric of the contract is a number or null (null = denominator was 0 / no data). */
export type MetricKey =
  | 'spend' | 'impressions' | 'reach' | 'frequency' | 'clicks' | 'link_clicks' | 'landing_views' | 'checkouts'
  | 'meta_purchases' | 'meta_purchase_value' | 'ctr' | 'cpm' | 'cpc' | 'meta_cpa' | 'meta_roas'
  | 'orders' | 'cancelled' | 'revenue' | 'units' | 'aov' | 'shipped' | 'in_transit' | 'pending' | 'delivered'
  | 'returned' | 'revenue_delivered' | 'cancel_rate' | 'effectiveness' | 'return_rate' | 'conversion_rate'
  | 'cpa_order' | 'cpa_shipped' | 'cpa_delivered' | 'margin_delivered' | 'return_losses' | 'profit_real'
  | 'profit_projected' | 'roas_real' | 'profit_per_delivered' | 'breakeven_cpa';
export type MetricSet = Record<MetricKey, number | null>;
export type Verdict = 'escalar' | 'mantener' | 'revisar' | 'sin datos';
export type ProductMetrics = MetricSet & { key: string; name: string; verdict: Verdict; verdict_reason: string };
export interface CampaignMetrics {
  id: string; name: string; product_key: string | null; source: 'manual' | 'auto' | 'none'; spend: number;
  impressions: number; link_clicks: number; meta_purchases: number; ctr: number | null; cpm: number | null; cpc: number | null; meta_cpa: number | null;
}
export interface DailyMetrics { date: string; spend: number; orders: number; delivered: number; returned: number; revenue: number; profit_real: number; }
export interface MetricsReport {
  period: { from: string; to: string; days: number };
  sources: { meta_configured: boolean; meta_synced_at: string | null; dropi_synced_at: string | null; orders_last_at: string | null };
  totals: MetricSet;
  products: ProductMetrics[];
  unassigned: { spend: number; campaigns: number };
  campaigns: CampaignMetrics[];
  daily: DailyMetrics[];
  data_quality: { missing_cost_orders: number; estimated_freight_orders: number; unmapped_lines: number; warnings: string[] };
  notes: string[];
  product_keys: string[];
}

export interface Integration {
  key: 'dropi' | 'whatsapp' | 'shopify' | 'claude' | string; name: string; kind: 'mcp' | 'api'; connected: boolean;
  detail: string | null; mode: 'oauth' | 'token' | 'demo' | null; simulated?: boolean; url: string | null; expires_at: string | null;
  last_error: string | null; tools: string[] | null;
}
export interface IntegrationHealth { key: 'dropi' | 'whatsapp' | 'anthropic' | 'shopify' | string; name: string; status: 'ok' | 'warn' | 'down'; detail: string; checked_at: string; }
export interface McpTestResult { ok: boolean; tools: { name: string; description: string }[]; error: string | null; }
export interface ToolCallData { server: 'dropi' | 'tuyos' | string; tool: string; args?: Record<string, unknown>; summary?: string; ok?: boolean; ms?: number; error?: string; }
export interface IntegrationAlert { key: string; level: 'error' | 'warning'; message: string; at: string; action_url: string | null; }

export interface DemoInfo {
  demo: true; password_hint: string | null; dropi_mode: 'demo' | 'hybrid';
  whatsapp: string; shopify: string; claude: boolean;
}
export interface DemoCall {
  seq: number; at: string; tool: string; args: Record<string, unknown>; summary: string; ok: boolean; ms: number; simulated: boolean;
}
export interface DemoMessage {
  id: number; direction: 'inbound' | 'outbound'; body: string; template: string | null; status: string; created_at: string;
}
export interface DemoDropiOrder {
  dropi_id: string; status: string; customer_name: string; phone: string; city: string; total: number;
  tracking_code: string | null; carrier: string | null; shop_order_number: string; novelty: string;
  updated_at: string; next_status: string | null;
}
export interface DemoPhone { phone: string; name: string; profile: 'segura' | 'riesgosa' | 'sin_huella'; }
export interface DemoStep {
  ok: boolean; message: string; order: Order | null; events: OrderEvent[]; messages: DemoMessage[]; calls: DemoCall[]; jobs: string[];
}
export interface DemoState {
  orders: Order[]; dropi: DemoDropiOrder[]; phones: DemoPhone[]; statuses: string[]; calls: DemoCall[];
  last_sync: Record<string, unknown> | null; dropi_mode: 'demo' | 'hybrid';
}
export type DemoScenario = 'normal' | 'riesgoso' | 'faltan_datos' | 'shopify_sube';
export type DemoProduct = 'candela' | 'bloom' | 'olla';
export type DemoJob = 'dispatch' | 'sync' | 'sweep';
export type DemoFeature =
  | 'dropi_rechaza' | 'ciudad' | 'talla_color' | 'palabras_naturales' | 'novedad_sin_respuesta'
  | 'mensaje_sin_respuesta' | 'integracion_caida' | 'integracion_restablecida';

/** localStorage key of the bearer token. */
const KEY = 'tuyoya_token';

@Injectable({ providedIn: 'root' })
export class Api {
  private http = inject(HttpClient);
  private router = inject(Router);
  readonly loggedIn = signal(!!this.token);
  /** Demo-mode info; stays null in production (the endpoint answers 404). */
  readonly demo = signal<DemoInfo | null>(null);
  /** Integration alerts (e.g. Dropi session down); empty when everything is fine. */
  readonly alerts = signal<IntegrationAlert[]>([]);

  get token(): string | null {
    try { return localStorage.getItem(KEY); } catch { return null; }
  }

  login(password: string) {
    return this.http.post<{ token: string }>('/api/auth/login', { password }).pipe(
      tap(({ token }) => {
        try { localStorage.setItem(KEY, token); } catch { /* private mode */ }
        this.loggedIn.set(true);
      }),
    );
  }

  /** Asks /api/demo/info; a 404 (production) or any error leaves `demo` null and hides the demo UI. */
  loadDemo() {
    this.http.get<DemoInfo>('/api/demo/info').subscribe({
      next: (d) => this.demo.set(d && d.demo ? d : null),
      error: () => this.demo.set(null),
    });
  }
  /** Refreshes `alerts` from /api/integrations/alerts; an error is treated as no alerts. */
  loadAlerts() {
    this.http.get<IntegrationAlert[]>('/api/integrations/alerts').subscribe({
      next: (a) => this.alerts.set(Array.isArray(a) ? a : []),
      error: () => this.alerts.set([]),
    });
  }
  demoState() { return this.http.get<DemoState>('/api/demo/state'); }
  demoNewOrder(scenario: DemoScenario = 'normal', product: DemoProduct = 'candela') {
    return this.http.post<DemoStep>('/api/demo/orders', { scenario, product });
  }
  demoInbound(body: { text: string; order_id?: number | null; phone?: string | null }) {
    return this.http.post<DemoStep>('/api/demo/inbound', body);
  }
  demoDropi(orderId: number, status?: string | null, novelty = '') {
    return this.http.post<DemoStep>(`/api/demo/orders/${orderId}/dropi`, { status: status ?? null, novelty });
  }
  demoRun(job: DemoJob) { return this.http.post<DemoStep>('/api/demo/run', { job }); }
  demoScenario(key: DemoFeature) { return this.http.post<DemoStep>('/api/demo/scenarios', { key }); }
  demoReset() { return this.http.post<{ ok: boolean; orders: number }>('/api/demo/reset', {}); }

  logout() {
    try { localStorage.removeItem(KEY); } catch { /* ignore */ }
    this.loggedIn.set(false);
    this.router.navigateByUrl('/login');
  }

  orders(status?: string, traffic?: string) {
    return this.http.get<Order[]>('/api/orders', { params: { limit: 100, ...(status ? { status } : {}), ...(traffic ? { traffic } : {}) } });
  }
  order(id: number) { return this.http.get<OrderDetail>(`/api/orders/${id}`); }
  pushKey() { return this.http.get<{ key: string }>('/api/push/key'); }
  pushSubscribe(sub: PushSubscriptionJSON) { return this.http.post('/api/push/subscribe', sub); }
  pushTest() { return this.http.post<{ delivered: number }>('/api/push/test', {}); }
  sweep() { return this.http.get<Sweep>('/api/sweeps/last'); }
  runSweep() { return this.http.post('/api/sweeps/run', {}); }
  carriers(days = 180) { return this.http.get<CarrierReport>('/api/carriers', { params: { days } }); }
  syncCarriers() { return this.http.post<{ queued: boolean }>('/api/carriers/sync', {}); }
  suggestCarrier(city: string, department: string, total: number) {
    return this.http.get<CarrierSuggestion>('/api/carriers/suggest', { params: { city, department, total } });
  }
  stock() { return this.http.get<StockReport>('/api/stock'); }
  refreshStock() { return this.http.post<{ queued: boolean }>('/api/stock/refresh', {}); }
  metrics(from: string, to: string) { return this.http.get<MetricsReport>('/api/metrics', { params: { from, to } }); }
  /** product_key: a product key, 'ignore', or null to remove the manual override. */
  setCampaignProduct(id: string, productKey: string | null) {
    return this.http.put<{ campaign_id: string; product_key: string | null; source: string }>(
      `/api/metrics/campaigns/${encodeURIComponent(id)}`, { product_key: productKey });
  }
  syncMeta() { return this.http.post<{ queued: boolean }>('/api/metrics/sync', {}); }
  summary() { return this.http.get<Summary>('/api/orders/summary'); }
  action(id: number, action: OrderAction, note = '') {
    return this.http.post<OrderDetail>(`/api/orders/${id}/actions`, { action, note });
  }
  retryDropi(id: number) { return this.http.post<OrderDetail>(`/api/orders/${id}/retry-dropi`, {}); }
  noticeTemplates() { return this.http.get<NoticeTemplate[]>('/api/orders/notice-templates'); }
  sendNotice(id: number, template: string, reason = '') {
    return this.http.post<OrderDetail>(`/api/orders/${id}/notices`, { template, reason });
  }
  patchOrder(id: number, body: Partial<Order>) { return this.http.patch<OrderDetail>(`/api/orders/${id}`, body); }

  board(status = '') { return this.http.get<BoardList>('/api/board/tasks', { params: status ? { status } : {} }); }
  task(id: number) { return this.http.get<BoardTask>(`/api/board/tasks/${id}`); }
  createTask(body: { title: string; description?: string; gate?: number; product?: string; assignee?: string }) {
    return this.http.post<BoardTask>('/api/board/tasks', body);
  }
  patchTask(id: number, body: { status?: string; comment?: string; assignee?: string }) {
    return this.http.patch<BoardTask>(`/api/board/tasks/${id}`, body);
  }
  integrations() { return this.http.get<Integration[]>('/api/integrations'); }
  integrationsHealth() { return this.http.get<IntegrationHealth[]>('/api/integrations/health'); }
  connectDropi() { return this.http.post<{ authorize_url: string }>('/api/integrations/dropi/connect', {}); }
  disconnectDropi() { return this.http.post<{ ok: boolean }>('/api/integrations/dropi/disconnect', {}); }
  testDropi() { return this.http.post<McpTestResult>('/api/integrations/dropi/test', {}); }
  conversations() { return this.http.get<Conversation[]>('/api/conversations'); }
  thread(phone: string) { return this.http.get<Thread>(`/api/conversations/${phone.replace('+', '')}`); }
  markRead(phone: string) { return this.http.post(`/api/conversations/${phone.replace('+', '')}/read`, {}); }
  send(phone: string, text: string) {
    return this.http.post<ChatMessage>(`/api/conversations/${phone.replace('+', '')}/messages`, { text });
  }
  reanswer(phone: string) {
    return this.http.post<{ order_id: number; message_id: number }>(
      `/api/conversations/${phone.replace('+', '')}/reanswer`, {});
  }
}

/**
 * Adds `Authorization: Bearer <token>` to every request and logs out on a 401 (except the login
 * call itself, where 401 means a wrong password).
 */
export const authInterceptor: HttpInterceptorFn = (req, next) => {
  const api = inject(Api);
  const token = api.token;
  const authed = token ? req.clone({ setHeaders: { Authorization: `Bearer ${token}` } }) : req;
  return next(authed).pipe(
    tap({ error: (e) => { if (e.status === 401 && !req.url.includes('/auth/login')) api.logout(); } }),
  );
};
