/**
 * "Hoy" page: order counts by group, the attention queue (what needs a human decision) and the
 * result of the last shipment sweep. Data from /api/orders/summary and /api/sweeps/last, reloaded
 * every 15 s; "Revisar envíos" queues a sweep through POST /api/sweeps/run. A "Stock" card lists the
 * products at risk/critical/out from /api/stock (reloaded at most once a minute; hidden when none).
 */

import { Component, OnDestroy, OnInit, computed, inject, signal } from '@angular/core';
import { DatePipe } from '@angular/common';
import { Router, RouterLink } from '@angular/router';
import { Api, BoardTask, MetricsReport, Order, StockProduct, Summary, Sweep, SweepItem } from '../api';
import { Icon } from '../icon';
import { Onboarding } from '../onboarding';
import { Notifications } from '../notifications';
import { Palette } from '../palette';
import { Theme } from '../theme';
import { TRAFFIC_LABEL, TRAFFIC_LEVELS, TrafficDot } from '../traffic';
import { DROPI_ORDERS_URL, bogotaToday, shiftDay, GROUPS, daysText, runsOutText, stockTone, dropiNote, needsDropiConfirm, STATUS_LABEL, ago, firstName, fullDate, initials, money, productLabel, properName, step, today, tone } from '../ui';

@Component({
  selector: 'app-summary',
  imports: [DatePipe, RouterLink, Icon, Onboarding, TrafficDot],
  template: `
    <main class="page">
      <app-onboarding />
      <header class="top bar">
        <div>
          <h1>Hoy</h1>
          <small>{{ date }}</small>
        </div>
        <div class="top-actions">

          <button class="sm" (click)="sweepNow()" [disabled]="sweeping()">
            <app-icon name="refresh" [size]="15" />{{ sweeping() ? 'Revisando…' : 'Revisar envíos' }}
          </button>
          <button class="search search-btn only-desk" (click)="palette.open()" aria-label="Buscar pedido, cliente o guía">
            <app-icon name="search" [size]="15" />
            <span class="grow">Buscar pedido, cliente o guía</span>
            <span class="kbd">Ctrl K</span>
          </button>
          <button class="icon-btn only-mobile" aria-label="Buscar" (click)="palette.open()">
            <app-icon name="search" [size]="17" />
          </button>
          <button class="icon-btn only-mobile" [attr.aria-label]="theme.current() === 'dark' ? 'Tema claro' : 'Tema oscuro'" (click)="theme.toggle()">
            <app-icon [name]="theme.current() === 'dark' ? 'sun' : 'moon'" [size]="17" />
          </button>
          @if (push.supported) {
            <button class="icon-btn only-mobile" aria-label="Avisos" (click)="bell()">
              <app-icon name="bell" [size]="17" />
              @if (push.state() === 'off') { <i class="alert-dot"></i> }
            </button>
          }
        </div>
      </header>

      @if (data()) {
        <section class="stats" aria-label="Indicadores">
          @for (s of stats(); track s.key) {
            <a class="stat t-{{ s.tone }}" routerLink="/pedidos" [queryParams]="{ status: 'g:' + s.key }">
              <b>{{ s.n }}</b><span>{{ s.label }}</span>
            </a>
          }
        </section>

        @if (data()?.traffic_counts; as tc) {
          <section class="stats traffic-stats" aria-label="Semáforo de rentabilidad">
            @for (l of trafficLevels; track l) {
              <a class="stat" routerLink="/pedidos" [queryParams]="{ traffic: l }">
                <b>{{ tc[l] ?? 0 }}</b><span><app-traffic [level]="l" [label]="false" /> {{ trafficLabel[l] }}</span>
              </a>
            }
          </section>
        }

        <div class="hoy">
          <div class="hoy-main">
            <section class="stack">
              <div class="sec-head">
                <h2>Requiere tu decisión <span class="mono sub">{{ attention().length + approvals().length }}</span></h2>
              </div>
              <div class="card rows">
                @for (o of attention(); track o.id) {
                  <div class="decision t-{{ dropiConfirm(o.status_reason) ? 'amber' : tone(o.status) }}">
                    <span class="dot"></span>
                    <div class="grow">
                      <span class="title">{{ properName(o.customer_name) }} <span class="mono sub">{{ o.shopify_name }}</span> <app-traffic [level]="o.traffic" [reason]="o.traffic_reason" /></span>
                      <span class="sub">{{ o.status_reason || label(o.status) }} · {{ o.city }} · {{ money(o.total) }}</span>
                    </div>
                    <div class="row-btns">
                      @if (o.phone) {
                        <a class="btn sm icon-only" [href]="'tel:' + o.phone" aria-label="Llamar"><app-icon name="phone" [size]="15" /></a>
                        <a class="btn sm icon-only" [routerLink]="['/chats', o.phone.replace('+', '')]" aria-label="Abrir chat"><app-icon name="chat" [size]="15" /></a>
                      }
                      @if (dropiConfirm(o.status_reason)) {
                        <a class="btn sm primary" [href]="dropiUrl" target="_blank" rel="noopener">Abrir en Dropi<app-icon name="external" [size]="14" /></a>
                      } @else {
                        <a class="btn sm primary" routerLink="/pedidos" [queryParams]="{ id: o.id }">Resolver</a>
                      }
                    </div>
                  </div>
                }
                @for (t of approvals(); track t.id) {
                  <a class="trow t-amber" routerLink="/tablero" [queryParams]="{ id: t.id }">
                    <span class="dot"></span>
                    <div class="grow">
                      <span class="title">{{ t.title }}</span>
                      <span class="sub">{{ t.assignee || t.created_by }}@if (t.gate) { · {{ t.gate_name }} }</span>
                    </div>
                    <span class="pill t-amber">Para aprobar</span>
                  </a>
                }
                @if (!attention().length && !approvals().length) {
                  <div class="empty-state">
                    <b>Nada pendiente de ti</b>
                    <span>TuyOS confirma, despacha y sigue los envíos. Te aviso aquí cuando algo necesite tu decisión.</span>
                  </div>
                }
              </div>
            </section>

            <section class="stack only-desk">
              <div class="sec-head">
                <h2>Pedidos recientes</h2>
                <a routerLink="/pedidos">Ver todos</a>
              </div>
              <div class="card tbl-wrap">
                <table class="tbl">
                  <thead>
                    <tr><th>Pedido</th><th>Cliente</th><th class="only-desk">Producto</th><th class="only-desk">Transportadora</th><th class="num">Uds</th><th class="num">Total</th><th>Estado</th><th>Semáforo</th><th class="num">Fecha</th></tr>
                  </thead>
                  <tbody>
                    @for (o of recent(); track o.id) {
                      <tr (click)="go(o.id)">
                        <td class="mono sub">{{ o.shopify_name }}</td>
                        <td><span class="title">{{ properName(o.customer_name) }}</span><br><span class="sub">{{ o.city }}</span></td>
                        <td class="only-desk">{{ productLabel(o) }}</td>
                        <td class="sub only-desk">{{ o.carrier || '—' }}</td>
                        <td class="num mono">{{ o.quantity }}</td>
                        <td class="num mono">{{ money(o.total) }}</td>
                        <td><span class="pill t-{{ tone(o.status) }}">{{ label(o.status) }}</span>@if (dnote(o)) {<br><span class="sub">{{ dnote(o) }}</span>}</td>
                        <td><app-traffic [level]="o.traffic" [reason]="o.traffic_reason" /></td>
                        <td class="num sub" [title]="fullDate(o.created_at)">{{ ago(o.created_at) }}</td>
                      </tr>
                    }
                  </tbody>
                </table>
              </div>
            </section>

            <section class="stack only-mobile">
              <div class="sec-head">
                <h2>En camino</h2>
                <a routerLink="/pedidos" [queryParams]="{ status: 'g:way' }">Ver todos</a>
              </div>
              <div class="card list-card">
                @for (o of onTheWay(); track o.id) {
                  <a class="ship" routerLink="/pedidos" [queryParams]="{ id: o.id }">
                    <div class="ship-top">
                      <span class="title sm">{{ firstName(properName(o.customer_name)) }} <span class="mono sub">{{ o.shopify_name }}</span></span>
                      <span class="sub xs">{{ o.city }}@if (o.carrier) { · {{ o.carrier }} }</span>
                    </div>
                    <div class="bars" [class.bad]="o.status === 'incident'">
                      @for (i of segments; track i) { <i [class.on]="i <= step(o.status)"></i> }
                    </div>
                    <span class="ship-st" [class.bad]="o.status === 'incident'">{{ label(o.status) }}</span>
                  </a>
                } @empty { <p class="sub pad">No hay pedidos en camino.</p> }
              </div>
            </section>
          </div>

          <aside class="hoy-side">
            @if (numbers(); as n) {
              <section class="stack">
                <div class="sec-head"><h2>Hoy en números</h2><a routerLink="/metrics">Ver métricas</a></div>
                <a class="card stats-mini" routerLink="/metrics">
                  <div><span>Pedidos hoy</span><b>{{ n.orders }}</b></div>
                  <div><span>Gasto hoy</span><b>{{ n.spend }}</b></div>
                  <div><span>Ganancia real · 7 días</span><b [class.err]="n.loss">{{ n.profit }}</b></div>
                </a>
              </section>
            }
            @if (stockAlerts().length) {
              <section class="stack">
                <div class="sec-head"><h2>Stock</h2><a routerLink="/stock">Ver termómetro</a></div>
                <div class="card rows">
                  @for (p of stockAlerts(); track p.key) {
                    <a class="trow" routerLink="/stock">
                      <span class="pill t-{{ stockTone(p.level) }}">{{ p.level_label }}</span>
                      <div class="grow"><span class="title">{{ p.name }}</span>@if (runsOutText(p.runs_out_on, p.level === 'out'); as when) { <small class="sub"> · {{ when }}</small> }</div>
                      <span class="sub mono">{{ p.level === 'out' ? '0 días' : daysText(p.days_left) }}</span>
                    </a>
                  }
                </div>
              </section>
            }
            <section class="stack">
              <h2>Seguimiento de envíos</h2>
              <div class="card stack">
                @if (sweep().at) {
                  <p class="sub">Última revisión <span class="mono">{{ sweep().at | date: 'dd/MM HH:mm' }}</span>
                    @if (!sweep().configured) { · el agente copia los estados de Dropi cada 3 h }</p>
                  @if (sweep().wallet; as w) {
                    <p class="sub" [class.err]="w.low">Saldo Dropi <span class="mono">{{ money(w.balance) }}</span>@if (w.low) { · recárgalo }</p>
                  }
                  @for (g of sweepGroups(); track g.title) {
                    @if (g.items.length) {
                      <h3>{{ g.title }} · {{ g.items.length }}</h3>
                      @for (i of g.items; track i.order_id) {
                        <a class="line-row" routerLink="/pedidos" [queryParams]="{ id: i.order_id }">
                          <b>{{ i.name }}</b> {{ firstName(i.customer) }} · {{ i.city }} · {{ i.days }} d
                          @if (i.risk) { <span class="pill t-red">riesgo de devolución</span> }
                        </a>
                      }
                    }
                  }
                  @if (sweep().reminders_sent) { <p class="sub">Recordatorios de recogida enviados: {{ sweep().reminders_sent }}</p> }
                } @else if (sweepFailed()) {
                  <p class="sub err">No se pudo cargar el seguimiento de envíos.</p>
                  <button type="button" class="btn sm primary" (click)="load()">Reintentar</button>
                } @else {
                  <p class="sub">Aún no se ha revisado ningún envío.</p>
                }
              </div>
            </section>

            @if (agents().length) {
              <section class="stack">
                <div class="sec-head"><h2>Agentes trabajando</h2><a routerLink="/tablero">Tablero</a></div>
                <div class="card rows">
                  @for (a of agents(); track a.name) {
                    <div class="trow">
                      <span class="avatar t-green">{{ initials(a.name) }}</span>
                      <div class="grow"><span class="title">{{ a.name }}</span><span class="sub">{{ a.task }}</span></div>
                    </div>
                  }
                </div>
              </section>
            }

            <button class="link only-mobile logout" (click)="api.logout()"><app-icon name="logout" [size]="15" />Salir</button>
          </aside>
        </div>
      } @else if (failed()) {
        <div class="card empty-state" role="alert">
          <b>No se pudo cargar el resumen</b>
          <span>Revisa la conexión e inténtalo de nuevo.</span>
          <button type="button" class="btn sm primary" (click)="load()">Reintentar</button>
        </div>
      } @else {
        <div aria-busy="true" aria-label="Cargando" class="stack loading">
          <div class="stats">
            @for (i of [1, 2, 3, 4]; track i) { <div class="stat"><span class="skel line sk-a"></span><span class="skel line sk-b"></span></div> }
          </div>
          <div class="card stack">
            @for (i of [1, 2, 3]; track i) { <span class="skel row"></span> }
          </div>
          <div class="card stack only-desk">
            @for (i of [1, 2, 3, 4, 5, 6]; track i) { <span class="skel row"></span> }
          </div>
        </div>
      }
    </main>
  `,
  styles: [`
    .stats-mini { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; color: var(--ink); font-weight: 400; }
    .stats-mini div { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
    .stats-mini span { font-size: 11.5px; color: var(--muted); }
    .stats-mini b { font: 500 15px 'Geist Mono', ui-monospace, monospace; overflow-wrap: anywhere; }
    .search-btn { flex: 0 0 auto; min-width: 280px; justify-content: flex-start; text-align: left; font-weight: 400; font-size: 13px; }
    .search-btn:hover { background: var(--card); border-color: var(--line-strong); color: var(--muted); }
    .search-btn .grow { flex-direction: row; }
    .loading .stat { gap: 8px; border-bottom: 0; }
    .sk-a { width: 60%; } .sk-b { width: 35%; height: 20px; }
    .loading .card { gap: 8px; }
  `],
})
export class SummaryPage implements OnInit, OnDestroy {
  protected api = inject(Api);
  protected push = inject(Notifications);
  protected theme = inject(Theme);
  private router = inject(Router);
  protected date = today();
  protected segments = [1, 2, 3, 4];
  protected trafficLevels = TRAFFIC_LEVELS;
  protected trafficLabel = TRAFFIC_LABEL;
  protected tone = tone;
  protected initials = initials;
  protected firstName = firstName;
  protected money = money;
  protected productLabel = productLabel;
  protected properName = properName;
  protected ago = ago;
  protected fullDate = fullDate;
  protected palette = inject(Palette);
  protected step = step;
  protected dropiConfirm = needsDropiConfirm;
  protected dropiUrl = DROPI_ORDERS_URL;
  protected stockTone = stockTone;
  protected daysText = daysText;
  protected runsOutText = runsOutText;

  data = signal<Summary | null>(null);
  orders = signal<Order[]>([]);
  tasks = signal<BoardTask[]>([]);
  sweep = signal<Sweep>({});
  sweeping = signal(false);
  failed = signal(false);
  sweepFailed = signal(false);
  stock = signal<StockProduct[]>([]);
  private stockAt = 0;

  /** "Hoy en números" card: today's orders and spend plus the 7-day real profit; null (hidden) if the call fails. */
  private todayM = signal<MetricsReport | null>(null);
  private weekM = signal<MetricsReport | null>(null);
  private metricsAt = 0;
  numbers = computed(() => {
    const t = this.todayM()?.totals, w = this.weekM()?.totals;
    if (!t || !w) return null;
    const m = (v: number | null) => (v == null ? '—' : v < 0 ? '−' + money(-v) : money(v));
    return { orders: t.orders ?? 0, spend: m(t.spend), profit: m(w.profit_real), loss: (w.profit_real ?? 0) < 0 };
  });

  stockAlerts = computed(() => this.stock().filter((p) => p.level === 'risk' || p.level === 'critical' || p.level === 'out'));

  attention = computed(() => this.data()?.attention ?? []);
  approvals = computed(() => this.tasks().filter((t) => t.status === 'review'));
  onTheWay = computed(() => this.orders().filter((o) => GROUPS[2].statuses.includes(o.status)).slice(0, 8));
  recent = computed(() => this.orders().filter((o) => !o.is_test).slice(0, 8));
  columns = computed(() => GROUPS.map((g) => ({ ...g, items: this.orders().filter((o) => g.statuses.includes(o.status)) })));
  stats = computed(() => {
    const c = this.data()?.counts ?? {};
    const sum = (keys: string[]) => keys.reduce((n, k) => n + (c[k] || 0), 0);
    return [
      { key: 'decide', label: 'Decides tú', tone: 'red', n: sum(GROUPS[0].statuses) },
      { key: 'waiting', label: 'Por confirmar', tone: 'amber', n: sum(GROUPS[1].statuses) },
      { key: 'way', label: 'En camino', tone: 'blue', n: sum(GROUPS[2].statuses) },
      { key: 'closed', label: 'Entregados', tone: 'green', n: c['delivered'] || 0 },
    ];
  });
  agents = computed(() => {
    const seen = new Map<string, string>();
    for (const t of this.tasks()) {
      if (t.status !== 'doing' && t.status !== 'review') continue;
      const name = t.assignee || t.created_by;
      if (name && name !== 'german' && !seen.has(name)) seen.set(name, t.title);
    }
    return [...seen].slice(0, 6).map(([name, task]) => ({ name, task }));
  });

  sweepGroups(): { title: string; items: SweepItem[] }[] {
    const s = this.sweep();
    return [
      { title: 'Novedades', items: s.incidents ?? [] },
      { title: 'Estancados', items: s.stalled ?? [] },
      { title: 'En oficina', items: s.at_office ?? [] },
      { title: 'Sin guía hace días', items: s.awaiting_guide_stalled ?? [] },
      { title: 'Devolviéndose', items: s.returning ?? [] },
      { title: 'Novedad sin respuesta del cliente', items: s.novelty_unanswered ?? [] },
    ];
  }

  private timer?: ReturnType<typeof setInterval>;

  ngOnInit() {
    this.load();
    this.timer = setInterval(() => this.load(), 15000);
  }
  ngOnDestroy() { clearInterval(this.timer); }

  go(id: number) { this.router.navigate(['/pedidos'], { queryParams: { id } }); }

  dnote = dropiNote;
  label(s: string) { return STATUS_LABEL[s] ?? s; }

  bell() {
    if (this.push.state() === 'on') this.push.test();
    else this.push.enable();
  }

  sweepNow() {
    this.sweeping.set(true);
    this.api.runSweep().subscribe({
      next: () => setTimeout(() => { this.load(); this.sweeping.set(false); }, 4000),
      error: () => this.sweeping.set(false),
    });
  }

  private load() {
    this.api.summary().subscribe({
      next: (d) => { this.data.set(d); this.failed.set(false); },
      error: () => this.failed.set(true),
    });
    this.api.orders().subscribe({ next: (o) => this.orders.set(o), error: () => this.failed.set(true) });
    this.api.board().subscribe((b) => this.tasks.set(b.items));
    this.api.sweep().subscribe({
      next: (d) => { this.sweep.set(d); this.sweepFailed.set(false); },
      error: () => this.sweepFailed.set(true),
    });
    if (Date.now() - this.metricsAt >= 60_000) {
      this.metricsAt = Date.now();
      const t = bogotaToday();
      this.api.metrics(t, t).subscribe({ next: (r) => this.todayM.set(r), error: () => this.todayM.set(null) });
      this.api.metrics(shiftDay(t, -6), t).subscribe({ next: (r) => this.weekM.set(r), error: () => this.weekM.set(null) });
    }
    if (Date.now() - this.stockAt >= 60_000) {
      this.stockAt = Date.now();
      this.api.stock().subscribe({ next: (r) => this.stock.set(r.products ?? []), error: () => this.stock.set([]) });
    }
  }
}
