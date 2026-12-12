/**
 * Orders page ("Pedidos"): filterable list, order detail with its event timeline and the
 * owner's actions (confirm, cancel, resend, edit data, send a notice template, copy text).
 * Reloads every 15 s. `describe` turns each backend event type into the Spanish line of the
 * timeline; an unknown type falls back to its raw name.
 */

import { DatePipe } from '@angular/common';
import { Component, OnDestroy, OnInit, computed, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { ActivatedRoute, Router } from '@angular/router';
import { Api, NoticeTemplate, Order, OrderAction, OrderDetail, OrderEvent } from '../api';
import { Icon } from '../icon';
import { ToolTrace } from '../tool-trace';
import { TrafficDot, TrafficFilter, TrafficFilterValue, asTraffic, byTraffic, copSigned } from '../traffic';
import { GROUPS, STATUS_LABEL, dropiNote, noveltyLine, ago, copy, fullDate, groupOf, guide, money, nextStep, phone, properName, tone } from '../ui';
import { productLabel, productName } from '../ui';

export { STATUS_LABEL } from '../ui';
const EDITABLE = ['customer_name', 'phone', 'department', 'city', 'address1', 'address2'] as const;
const LABEL: Record<string, string> = {
  customer_name: 'Nombre', phone: 'Teléfono', department: 'Departamento', city: 'Ciudad',
  address1: 'Dirección', address2: 'Barrio / referencia',
};
const PRE_DISPATCH = ['received', 'validated', 'needs_info', 'awaiting_confirmation', 'exception'];
const BAD = ['incident', 'exception', 'returning', 'returned', 'cancelled'];
const EMPTY: Record<string, string> = {
  '': 'Cuando entre un pedido nuevo aparece aquí.',
  'g:decide': 'Nada te espera. TuyOS te avisa cuando un pedido necesite tu decisión.',
  'g:waiting': 'No hay pedidos esperando confirmación del cliente.',
  'g:way': 'No hay pedidos en camino por ahora.',
  'g:closed': 'Todavía no hay pedidos cerrados.',
};
const norm = (s: string) => s.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();

interface Step { title: string; when: string; bad: boolean; }

@Component({
  selector: 'app-orders',
  imports: [DatePipe, FormsModule, Icon, ToolTrace, TrafficDot, TrafficFilter],
  styles: [`
    .cc-tbl { min-width: 480px; } .cc-tbl tbody tr { cursor: default; } .cc-tbl tr.pick td { background: var(--green-bg); font-weight: 600; }
    :host { display: block; }
    .workspace { min-height: 100vh; }
    .head { display: flex; align-items: baseline; gap: 8px; }
    .head .count { font: 12px 'Geist Mono', ui-monospace, monospace; color: var(--muted); }
    .toolbar { align-items: center; }
    .toolbar .search { flex: 1 1 240px; }
    .prod { display: block; flex: 0 1 220px; min-width: 160px; }
    .prod select { height: 34px; min-height: 34px; padding: 0 8px; }
    .profit { margin: 0; font-size: 13px; }
    .sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }
    .tbl .c-prod { max-width: 220px; }
    .tbl .prod-name { display: block; overflow: hidden; text-overflow: ellipsis; color: var(--ink); }
    .tbl td, .tbl th { white-space: nowrap; }
    .tbl td.cust { white-space: normal; min-width: 150px; }
    .tbl tbody tr:focus-visible { outline: 2px solid var(--focus); outline-offset: -2px; }
    .tbl tbody tr.sel td { background: var(--raised); }
    .tbl tbody tr.sel td:first-child { box-shadow: inset 3px 0 0 var(--accent); }
    .tbl tbody tr.test td { color: var(--muted); opacity: .75; }
    .tbl .id { font-family: 'Geist Mono', ui-monospace, monospace; color: var(--muted); font-size: 12px; }
    .tbl .name { font-weight: 500; display: block; }
    .tbl .under { display: block; font-size: 12px; color: var(--muted); }
    .tbl .under .m { display: none; }
    .tbl .tag { font-size: 10.5px; border: 1px solid var(--line); border-radius: 4px; padding: 0 4px; margin-left: 6px; color: var(--muted); font-weight: 400; }
    .skels { display: flex; flex-direction: column; gap: 6px; }
    .panel-head h1 { font-size: 15px; flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .panel-head .id { font-family: 'Geist Mono', ui-monospace, monospace; color: var(--muted); font-size: 12px; }
    .panel-body { flex: 1; min-height: 0; }
    .panel-body > * { flex-shrink: 0; }
    .block { display: flex; flex-direction: column; gap: 8px; }
    .next-row p { overflow-wrap: anywhere; }
    .next-foot .grow-btn { flex: 1 1 auto; }
    .kv .val { display: flex; align-items: flex-start; gap: 4px; }
    .kv .val b { flex: 0 1 auto; }
    .kv a b { color: inherit; }
    .ship-meta { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px 14px; border-top: 1px solid var(--line); padding-top: 10px; }
    .ship-meta > div { display: flex; flex-direction: column; gap: 1px; min-width: 0; }
    .ship-meta span { font-size: 11.5px; color: var(--muted); }
    .ship-meta .wide { grid-column: span 2; }
    .panel .card { padding: 12px 14px; display: flex; flex-direction: column; gap: 10px; }
    .panel .card.fold { display: block; }
    .panel .tl { gap: 12px; }
    .events li { overflow-wrap: anywhere; }
    .flash { position: fixed; left: 50%; bottom: calc(var(--tabbar) + 16px); transform: translateX(-50%); z-index: 40; box-shadow: none; border: 1px solid var(--line); background: var(--card); color: var(--ink); padding: 6px 12px; border-radius: 8px; font-size: 12.5px; }
    @media (min-width: 1024px) { .flash { bottom: 24px; } }
    @media (max-width: 639px) {
      .workspace-main { padding: 12px; }
      .tbl { min-width: 0; }
      .tbl td.cust { min-width: 0; }
      .tbl th, .tbl td { padding-left: 5px; padding-right: 5px; }
      .tbl td .sub { white-space: normal; overflow-wrap: anywhere; }
      .tbl .h-prod, .tbl .c-prod, .tbl .h-tot, .tbl .c-tot, .tbl .h-uds, .tbl .h-car, .tbl .h-upd, .tbl .c-uds, .tbl .c-car, .tbl .c-upd { display: none; }
      .tbl .under .m { display: inline; }
      .tbl th:first-child, .tbl td:first-child { padding-left: 12px; }
      .tbl th:last-child, .tbl td:last-child { padding-right: 12px; }
      .next-row { grid-template-columns: 1fr; gap: 2px; }
      .toolbar .seg { width: 100%; }
      .prod { flex: 1 1 100%; }
      .toolbar .seg button { flex: 1 1 auto; }
    }
  `],
  template: `
    <main class="workspace" [class.open]="!!detail()">
      <div class="workspace-body">
        <section class="workspace-main" aria-label="Lista de pedidos">
          <div class="head">
            <h1>Pedidos</h1>
            <span class="count">{{ orders().length }}</span>
          </div>
          <div class="toolbar">
            <label class="search">
              <app-icon name="search" [size]="16" />
              <input type="search" placeholder="Buscar pedido, cliente, celular, ciudad o guía" aria-label="Buscar pedidos" [ngModel]="query()" (ngModelChange)="query.set($event)" />
            </label>
            <label class="prod">
              <span class="sr">Producto</span>
              <select aria-label="Filtrar por producto" [ngModel]="product()" (ngModelChange)="setProduct($event)">
                <option value="">Todos los productos</option>
                @for (p of products(); track p.name) { <option [value]="p.name">{{ p.name }} · {{ p.n }}</option> }
              </select>
            </label>
            <app-traffic-filter [value]="traffic()" (valueChange)="setTraffic($event)" [counts]="trafficCounts()" />
            <div class="seg" role="group" aria-label="Filtrar por grupo">
              <button type="button" [class.on]="filter() === ''" (click)="setFilter('')">Todos <span class="n">{{ byProduct().length }}</span></button>
              @for (g of groups; track g.key) {
                <button type="button" [class.on]="filter() === 'g:' + g.key" (click)="setFilter('g:' + g.key)">{{ g.title }} <span class="n">{{ counts()[g.key] }}</span></button>
              }
            </div>
          </div>

          @if (detailFailed() !== null) {
            <div class="card empty-state" role="alert">
              <b>No se pudo abrir el pedido</b>
              <span>Revisa la conexión e inténtalo de nuevo.</span>
              <button type="button" class="btn sm primary" (click)="retryDetail()">Reintentar</button>
            </div>
          }
          @if (failed()) {
            <div class="card empty-state" role="alert">
              <app-icon name="box" [size]="20" />
              <b>No se pudieron cargar los pedidos</b>
              <span>Revisa la conexión e inténtalo de nuevo.</span>
              <button type="button" class="btn sm primary" (click)="load()">Reintentar</button>
            </div>
          } @else if (!loaded()) {
            <div class="skels" aria-busy="true" aria-label="Cargando pedidos">
              @for (i of skeletons; track i) { <span class="skel row"></span> }
            </div>
          } @else if (!orders().length) {
            <div class="card empty-state">
              <app-icon name="box" [size]="20" />
              <b>{{ query().trim() ? 'Sin resultados' : 'Sin pedidos' }}</b>
              <span>{{ query().trim() ? 'Ningún pedido coincide con “' + query().trim() + '”.' : emptyText() }}</span>
            </div>
          } @else {
            <div class="card tbl-wrap">
              <table class="tbl">
                <thead>
                  <tr>
                    <th>Pedido</th><th>Cliente</th><th class="h-prod">Producto</th><th class="num c-uds h-uds">Uds</th><th class="num h-tot">Total</th>
                    <th>Estado</th><th>Semáforo</th><th class="h-car">Transportadora</th><th class="h-upd">Actualizado</th>
                  </tr>
                </thead>
                <tbody>
                  @for (o of orders(); track o.id) {
                    <tr tabindex="0" [class.sel]="detail()?.id === o.id" [class.test]="o.is_test" (click)="open(o.id)" (keydown.enter)="open(o.id)">
                      <td class="id">{{ o.shopify_name }}</td>
                      <td class="cust">
                        <span class="name">{{ properName(o.customer_name) }}@if (o.is_test) { <span class="tag">prueba</span> }</span>
                        <span class="under">{{ o.city }}<span class="m"> · {{ money(o.total) }}<br>{{ productLabel(o) }}</span></span>
                      </td>
                      <td class="c-prod"><span class="prod-name" [title]="productLabel(o)">{{ productLabel(o) }}</span></td>
                      <td class="num c-uds">{{ o.quantity }}</td>
                      <td class="num mono c-tot">{{ money(o.total) }}</td>
                      <td><span class="pill t-{{ tone(o.status) }}">{{ label(o.status) }}</span>@if (dnote(o)) {<br><span class="sub">{{ dnote(o) }}</span>}@if (nline(o)) {<br><span class="sub">{{ nline(o) }}</span>}</td>
                      <td class="c-tr"><app-traffic [level]="o.traffic" [reason]="o.traffic_reason" /></td>
                      <td class="c-car">{{ o.carrier || '—' }}</td>
                      <td class="c-upd sub" [title]="fullDate(o.created_at)">{{ ago(o.created_at) }}</td>
                    </tr>
                  }
                </tbody>
              </table>
            </div>
          }
        </section>

        @if (detail(); as d) {
          <aside class="panel" aria-label="Detalle del pedido">
            <header class="panel-head">
              <button class="icon-btn only-desk" aria-label="Cerrar detalle" (click)="close()"><app-icon name="x" [size]="16" /></button>
              <button class="icon-btn only-mobile" aria-label="Volver a pedidos" (click)="close()"><app-icon name="back" [size]="18" /></button>
              <h1>{{ properName(d.customer_name) }}</h1>
              <span class="id">{{ d.shopify_name }}</span>
              <span class="pill t-{{ tone(d.status) }}">{{ label(d.status) }}</span>
            </header>

            <div class="panel-body">
              @if (next(); as n) {
                <section class="next t-{{ n.tone }}" aria-label="Siguiente paso">
                  <div class="next-row"><span>Qué pasó</span><p>{{ n.what }}</p></div>
                  <div class="next-row"><span>Sugerencia</span><p>{{ n.suggest }}</p></div>
                  <div class="next-foot">
                    @if (n.action !== 'none') {
                      @if (n.action === 'external') {
                        <a class="btn primary" [href]="n.href" target="_blank" rel="noopener">{{ n.cta }}<app-icon name="external" [size]="15" /></a>
                      } @else {
                        <button class="primary" [disabled]="saving()" (click)="run(n)">{{ n.cta }}</button>
                      }
                    }
                    @if (d.phone) {
                      <a class="btn" [href]="'tel:' + d.phone"><app-icon name="phone" [size]="16" />Llamar</a>
                      @if (n.action !== 'chat') {
                        <button type="button" (click)="chat(d)"><app-icon name="chat" [size]="16" />Chat</button>
                      }
                    }
                  </div>
                </section>
              }

              <section class="card" aria-label="Semáforo de rentabilidad">
                <h3 class="section-label">Semáforo</h3>
                <app-traffic [level]="d.traffic" [reason]="d.traffic_reason" />
                @if (asTraffic(d.traffic) && d.traffic_reason) { <p class="sub">{{ d.traffic_reason }}</p> }
                @if (d.margin != null || d.expected_profit != null) {
                  <p class="profit">
                    @if (d.margin != null) { <span>Ganancia si se entrega <b class="mono" [class.err]="d.margin < 0">{{ cop(d.margin) }}</b></span> }
                    @if (d.margin != null && d.expected_profit != null) { · }
                    @if (d.expected_profit != null) { <span>esperada <b class="mono" [class.err]="d.expected_profit < 0">{{ cop(d.expected_profit) }}</b></span> }
                  </p>
                }
              </section>

              @if (msg()) { <p class="toast" [class.err]="isErr()" role="status">{{ msg() }}</p> }

              <section class="card">
                <h3 class="section-label">Cliente</h3>
                <div class="kv">
                  <div>
                    <span>Celular</span>
                    <span class="copy"><b class="mono">{{ phone(d.phone) }}</b>
                      @if (d.phone) { <button type="button" aria-label="Copiar celular" (click)="cp(d.phone)"><app-icon name="copy" [size]="14" /></button> }
                    </span>
                  </div>
                  <div><span>Total contraentrega</span><b class="mono">{{ money(d.total) }}</b></div>
                  <div class="wide"><span>Productos</span><b>@for (p of d.products ?? []; track $index) { {{ p.quantity }} × {{ productName(p.title) }}@if (!$last) {, } } @empty { — }</b></div>
                  <div class="wide">
                    <span>Dirección</span>
                    <span class="copy"><b>{{ address(d) }}</b>
                      <button type="button" aria-label="Copiar dirección" (click)="cp(address(d))"><app-icon name="copy" [size]="14" /></button>
                    </span>
                  </div>
                </div>
              </section>

              <section class="card">
                <h3 class="section-label">Envío</h3>
                <ol class="tl">
                  @for (s of steps(); track $index) {
                    <li [class.bad]="s.bad"><i></i><div><b>{{ s.title }}</b><small>{{ s.when }}</small></div></li>
                  } @empty { <li class="none"><i></i><div><b>Sin movimientos todavía</b></div></li> }
                </ol>
                @if (d.status_reason) { <p class="note" [class.bad]="isBad(d.status)">{{ d.status_reason }}</p> }
                <div class="ship-meta">
                  <div class="wide">
                    <span>Guía</span>
                    <span class="copy"><b class="mono">{{ guide(d.tracking_code) }}</b>
                      @if (d.tracking_code) { <button type="button" aria-label="Copiar guía" (click)="cp(d.tracking_code)"><app-icon name="copy" [size]="14" /></button> }
                    </span>
                  </div>
                  <div class="wide"><span>Estado en Dropi</span><b class="mono">{{ d.dropi_status || '—' }}</b></div>
                  <div><span>Transportadora</span><b>{{ d.carrier || '—' }}</b></div>
                  <div>
                    <span>Dropi</span>
                    <span class="copy"><b class="mono">{{ d.dropi_order_id || '—' }}</b>
                      @if (d.dropi_order_id) { <button type="button" aria-label="Copiar id de Dropi" (click)="cp(d.dropi_order_id)"><app-icon name="copy" [size]="14" /></button> }
                    </span>
                  </div>
                </div>
              </section>

              @if (d.carrier_choice; as cc) {
                <section class="card" aria-label="Transportadora elegida">
                  <h3 class="section-label">Transportadora</h3>
                  <p><b>{{ cc.chosen }}</b>@if (cc.cheapest && cc.cheapest !== cc.chosen) { <small class="sub"> · la más barata era {{ cc.cheapest }}</small> }</p>
                  <p class="note">{{ cc.reason }}</p>
                  @if (cc.quotes.length) {
                    <div class="tbl-wrap">
                      <table class="tbl cc-tbl">
                        <thead><tr><th>Transportadora</th><th class="num">Costo</th><th class="num">Prob. entrega</th><th>Nivel</th><th class="num">Valor esperado</th><th>Elegida</th></tr></thead>
                        <tbody>
                          @for (q of cc.quotes; track q.carrier) {
                            <tr [class.pick]="q.chosen">
                              <td>{{ q.carrier }}</td>
                              <td class="num">{{ q.cost == null ? '—' : money(q.cost) }}</td>
                              <td class="num">{{ q.p == null ? '—' : q.p.toLocaleString('es-CO', { maximumFractionDigits: 0 }) + ' %' }}</td>
                              <td>{{ q.level }}</td>
                              <td class="num">{{ q.expected_value == null ? '—' : money(q.expected_value) }}</td>
                              <td>{{ q.chosen ? '✓' : '' }}</td>
                            </tr>
                          }
                        </tbody>
                      </table>
                    </div>
                  }
                </section>
              }

              @if (preDispatch(d.status)) {
                <section class="card">
                  <h3 class="section-label">Decisión</h3>
                  <div class="row-btns wrap">
                    <button class="primary grow" (click)="act('confirm')" [disabled]="saving()"><app-icon name="check" [size]="16" />Marcar confirmado</button>
                    <button class="grow" (click)="act('resend_confirmation')" [disabled]="saving()">Reenviar confirmación</button>
                    <button class="danger grow" (click)="act('cancel')" [disabled]="saving()">Cancelar pedido</button>
                  </div>
                </section>
              }

              @if (canRetryDropi(d)) {
                <section class="card">
                  <h3 class="section-label">Dropi no creó el pedido</h3>
                  <p class="sub xs">Revisa el detalle en el historial MCP, corrige los datos si hace falta y reintenta. TuyOS vuelve a preguntar a Dropi antes de crear, así que no se duplica.</p>
                  <button class="primary" (click)="retryDropi()" [disabled]="saving()"><app-icon name="send" [size]="16" />Reintentar en Dropi</button>
                </section>
              }

              <section class="card" id="avisar">
                <h3 class="section-label">Avisar al cliente</h3>
                <p class="sub xs">Plantillas aprobadas: llegan aunque hayan pasado 24 h sin que el cliente escriba.</p>
                <label>Plantilla
                  <select id="notice-select" [(ngModel)]="notice" name="notice">
                    @for (t of notices(); track t.name) { <option [value]="t.name">{{ noticeLabel[t.name] ?? t.name }}</option> }
                  </select>
                </label>
                @if (current()?.needs_reason) {
                  <label>Motivo de la novedad<input id="notice-reason" name="reason" [(ngModel)]="reason" placeholder="no encontraron a nadie en la dirección" /></label>
                }
                @if (current(); as t) { <p class="bubble outbound preview">{{ t.body }}</p> }
                <button class="primary" (click)="sendNotice()" [disabled]="saving() || !notice"><app-icon name="send" [size]="16" />Enviar aviso</button>
              </section>

              <details class="card fold" id="editar" [open]="editOpen()" (toggle)="editOpen.set($any($event.target).open)">
                <summary>Editar datos</summary>
                <div class="stack">
                  @for (f of fields; track f) {
                    <label>{{ names[f] }}<input [name]="f" [(ngModel)]="form[f]" /></label>
                  }
                  <button class="primary" (click)="save()" [disabled]="saving()">Guardar y revalidar</button>
                </div>
              </details>

              @if (hasTools(d)) {
                <section class="block" aria-label="Historial MCP">
                  <h3 class="section-label">Historial MCP</h3>
                  <app-tool-trace [events]="d.events" [full]="true" />
                </section>
              }

              <details class="card fold">
                <summary>Historial completo · {{ d.events.length }}</summary>
                <ul class="events">
                  @for (e of d.events.slice().reverse(); track $index) {
                    <li><small>{{ e.created_at | date: 'dd/MM HH:mm' }} · {{ e.source }}</small>{{ describe(e) }}</li>
                  }
                </ul>
              </details>
            </div>
          </aside>
        }
      </div>
    </main>
    @if (copied()) { <p class="flash" role="status">Copiado</p> }
  `,
})
export class Orders implements OnInit, OnDestroy {
  private api = inject(Api);
  private route = inject(ActivatedRoute);
  private router = inject(Router);
  protected tone = tone;
  protected money = money;
  protected productLabel = productLabel;
  protected productName = productName;
  protected phone = phone;
  protected guide = guide;
  protected ago = ago;
  protected fullDate = fullDate;
  protected properName = properName;
  protected groups = GROUPS;
  protected asTraffic = asTraffic;
  protected cop = copSigned;
  protected skeletons = [1, 2, 3, 4, 5, 6, 7, 8];

  all = signal<Order[]>([]);
  loaded = signal(false);
  failed = signal(false);
  detailFailed = signal<number | null>(null);
  detail = signal<OrderDetail | null>(null);
  filter = signal('');
  traffic = signal<TrafficFilterValue>('');
  query = signal('');
  saving = signal(false);
  msg = signal('');
  isErr = signal(false);
  copied = signal(false);
  editOpen = signal(false);
  fields = EDITABLE;
  names = LABEL;
  form: Record<string, string> = {};
  notices = signal<NoticeTemplate[]>([]);
  notice = '';
  reason = '';
  noticeLabel: Record<string, string> = {
    novedad_entrega: 'Novedad en la entrega',
    direccion_no_encontrada: 'Dirección no encontrada',
    pedido_despachado: 'Pedido despachado (guía)',
    sale_a_reparto: 'Sale hoy a entrega',
    retomar_conversacion: 'Retomar conversación',
    pedido_en_oficina: 'Pedido en oficina (a reclamar)',
  };

  product = signal('');
  products = computed(() => {
    const n = new Map<string, number>();
    for (const o of this.all()) for (const name of new Set((o.products ?? []).map((p) => productName(p.title)))) n.set(name, (n.get(name) ?? 0) + 1);
    return [...n].sort((a, b) => b[1] - a[1]).map(([name, count]) => ({ name, n: count }));
  });
  byProduct = computed(() => {
    const p = this.product();
    return p ? this.all().filter((o) => (o.products ?? []).some((x) => productName(x.title) === p)) : this.all();
  });
  trafficCounts = computed(() => {
    const out: Record<string, number> = { green: 0, yellow: 0, red: 0 };
    for (const o of this.byProduct()) if (o.traffic) out[o.traffic]++;
    return out;
  });
  counts = computed(() => {
    const out: Record<string, number> = {};
    for (const g of GROUPS) out[g.key] = this.byProduct().filter((o) => g.statuses.includes(o.status)).length;
    return out;
  });
  orders = computed(() => {
    const f = this.filter();
    const g = f.startsWith('g:') ? groupOf(f.slice(2)) : undefined;
    let list = byTraffic(g ? this.byProduct().filter((o) => g.statuses.includes(o.status)) : this.byProduct(), this.traffic());
    const q = this.query().trim();
    if (q) {
      const text = norm(q);
      const digits = q.replace(/\D/g, '');
      const num = q.replace('#', '');
      const isNum = /^#?\d+$/.test(q);
      list = list.filter((o) =>
        (isNum && o.shopify_name.includes(num))
        || norm(o.customer_name).includes(text)
        || norm(o.city ?? '').includes(text)
        || norm(productLabel(o)).includes(text)
        || norm(o.tracking_code ?? '').includes(text)
        || (digits.length >= 3 && (o.phone ?? '').replace(/\D/g, '').includes(digits)));
    }
    return list;
  });
  emptyText = computed(() => EMPTY[this.filter()] ?? 'No hay pedidos con este estado.');
  next = computed(() => { const d = this.detail(); return d ? nextStep(d, d.events) : null; });
  steps = computed<Step[]>(() => {
    const d = this.detail();
    if (!d) return [];
    const out: Step[] = [];
    for (const e of d.events) {
      const x = e.data as Record<string, any>;
      const when = new Date(e.created_at).toLocaleString('es-CO', { weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
      if (e.type === 'status_changed') out.push({ title: this.label(x['to']), when, bad: BAD.includes(x['to']) });
      else if (e.type === 'dropi_status') {
        const s = String(x['status'] ?? '');
        out.push({ title: 'Dropi: ' + s.toLowerCase(), when, bad: /NOVEDAD|DEVOL|INTENTO|NO EXISTE/i.test(s) });
      }
    }
    return out.slice(-6);
  });

  current() { return this.notices().find((t) => t.name === this.notice); }
  private timer?: ReturnType<typeof setInterval>;
  private copyTimer?: ReturnType<typeof setTimeout>;

  ngOnInit() {
    this.route.queryParamMap.subscribe((q) => {
      if (q.get('status') !== null) this.filter.set(q.get('status') ?? '');
      this.product.set(q.get('product') ?? '');
      this.traffic.set(asTraffic(q.get('traffic')) ?? '');
      const id = Number(q.get('id'));
      if (id && id !== this.detail()?.id) this.fetch(id);
      if (!id) this.detail.set(null);
      this.load();
    });
    this.api.noticeTemplates().subscribe((t) => { this.notices.set(t); this.notice = t[0]?.name ?? ''; });
    this.timer = setInterval(() => this.load(), 15000);
  }
  ngOnDestroy() { clearInterval(this.timer); clearTimeout(this.copyTimer); }

  dnote = dropiNote;
  nline = noveltyLine;
  label(s: string) { return STATUS_LABEL[s] ?? s; }
  hasTools(d: OrderDetail) { return d.events.some((e) => e.type === 'tool_call' || e.type === 'dropi_create_failed' || e.type === 'dropi_create_retry'); }
  /** Exception after a Dropi creation failure (since the last confirmation) and not in Dropi yet. */
  canRetryDropi(d: OrderDetail) {
    if (d.status !== 'exception' || d.dropi_order_id) return false;
    let failed = -1, confirmed = -1;
    d.events.forEach((e, i) => {
      if (e.type === 'dropi_create_failed') failed = i;
      else if (e.type === 'status_changed' && (e.data as Record<string, unknown>)['to'] === 'confirmed') confirmed = i;
    });
    return failed > confirmed;
  }
  isBad(s: string) { return BAD.includes(s); }
  preDispatch(s: string) { return PRE_DISPATCH.includes(s); }
  needsEdit(s: string) { return s === 'needs_info' || s === 'exception'; }
  address(d: Order) {
    return [d.address1, d.address2, d.city, d.department].filter((x) => x && x.trim()).join(', ');
  }

  load() {
    const f = this.filter();
    const status = f && !f.startsWith('g:') ? f : undefined;
    this.failed.set(false);
    this.api.orders(status).subscribe({
      next: (o) => { this.all.set(o); this.loaded.set(true); },
      error: () => this.failed.set(true),
    });
  }
  setProduct(v: string) {
    this.product.set(v);
    this.router.navigate([], { queryParams: { product: v || null }, queryParamsHandling: 'merge', replaceUrl: true });
  }
  setTraffic(v: TrafficFilterValue) {
    this.traffic.set(v);
    this.router.navigate([], { queryParams: { traffic: v || null }, queryParamsHandling: 'merge', replaceUrl: true });
  }
  setFilter(v: string) {
    this.filter.set(v);
    this.load();
    this.router.navigate([], { queryParams: { status: v || null }, queryParamsHandling: 'merge', replaceUrl: true });
  }

  open(id: number) {
    this.router.navigate([], { queryParams: { id }, queryParamsHandling: 'merge' });
  }
  close() {
    this.router.navigate([], { queryParams: { id: null }, queryParamsHandling: 'merge' });
  }
  private fetch(id: number) {
    this.detailFailed.set(null);
    this.api.order(id).subscribe({
      next: (d) => { this.show(d); window.scrollTo({ top: 0 }); },
      error: () => this.detailFailed.set(id),
    });
  }
  retryDetail() {
    const id = this.detailFailed();
    if (id !== null) this.fetch(id);
  }
  private show(d: OrderDetail) {
    this.detail.set(d);
    this.msg.set('');
    this.editOpen.set(this.needsEdit(d.status));
    this.form = Object.fromEntries(EDITABLE.map((f) => [f, (d[f] as string | null) ?? '']));
  }
  private done(n: OrderDetail, text: string) {
    this.saving.set(false); this.isErr.set(false); this.show(n); this.msg.set(text); this.load();
  }
  private fail(e: { error?: { detail?: string } }, text: string) {
    this.saving.set(false); this.isErr.set(true); this.msg.set(e.error?.detail ?? text);
  }

  async cp(text: string | null | undefined) {
    if (!text || !(await copy(text))) return;
    this.copied.set(true);
    clearTimeout(this.copyTimer);
    this.copyTimer = setTimeout(() => this.copied.set(false), 1600);
  }
  chat(d: Order) {
    if (d.phone) this.router.navigate(['/chats', d.phone.replace('+', '')]);
  }
  run(n: ReturnType<typeof nextStep>) {
    const d = this.detail();
    if (!d) return;
    if (n.action === 'confirm') this.act('confirm');
    else if (n.action === 'chat') this.chat(d);
    else if (n.action === 'copy') this.cp(n.copyText);
    else if (n.action === 'notice') {
      if (n.template && this.notices().some((t) => t.name === n.template)) this.notice = n.template;
      setTimeout(() => {
        const el = document.getElementById('notice-select');
        el?.scrollIntoView({ behavior: 'smooth', block: 'center' });
        (el as HTMLElement | null)?.focus({ preventScroll: true });
      });
    } else if (n.action === 'edit') {
      this.editOpen.set(true);
      setTimeout(() => {
        const el = document.querySelector<HTMLInputElement>('#editar input');
        el?.scrollIntoView({ behavior: 'smooth', block: 'center' });
        el?.focus({ preventScroll: true });
      });
    }
  }

  save() {
    const d = this.detail();
    if (!d) return;
    this.saving.set(true);
    this.api.patchOrder(d.id, this.form as Partial<Order>).subscribe({
      next: (n) => this.done(n, 'Guardado'),
      error: (e) => this.fail(e, 'No se pudo guardar'),
    });
  }

  act(action: OrderAction) {
    const d = this.detail();
    if (!d) return;
    const text = { confirm: '¿Marcar este pedido como confirmado?', cancel: '¿Cancelar este pedido?', resend_confirmation: '¿Reenviar el mensaje de confirmación al cliente?' }[action];
    if (!window.confirm(text)) return;
    this.saving.set(true);
    this.api.action(d.id, action).subscribe({
      next: (n) => this.done(n, 'Hecho'),
      error: (e) => this.fail(e, 'No se pudo'),
    });
  }

  retryDropi() {
    const d = this.detail();
    if (!d) return;
    if (!window.confirm('¿Reintentar la creación de este pedido en Dropi?')) return;
    this.saving.set(true);
    this.api.retryDropi(d.id).subscribe({
      next: (n) => this.done(n, 'Reintento en curso: se crea en Dropi en menos de un minuto'),
      error: (e) => this.fail(e, 'No se pudo reintentar'),
    });
  }

  sendNotice() {
    const d = this.detail();
    const t = this.current();
    if (!d || !t) return;
    if (t.needs_reason && !this.reason.trim()) { this.isErr.set(true); this.msg.set('Escribe el motivo de la novedad'); return; }
    if (!window.confirm(`¿Enviar "${this.noticeLabel[t.name] ?? t.name}" a ${d.customer_name}?`)) return;
    this.saving.set(true);
    this.api.sendNotice(d.id, t.name, this.reason).subscribe({
      next: (n) => { this.reason = ''; this.done(n, 'Aviso enviado'); },
      error: (e) => this.fail(e, 'No se pudo enviar'),
    });
  }

  private hhmm(iso: unknown): string {
    const d = new Date(String(iso));
    return isNaN(d.getTime()) ? '—' : d.toLocaleTimeString('es-CO', { hour: '2-digit', minute: '2-digit', hour12: false });
  }

  /** Spanish timeline line for one event; unknown event types show their raw name. */
  describe(e: OrderEvent): string {
    const x = e.data as Record<string, any>;
    switch (e.type) {
      case 'status_changed': return `${this.label(x['from'] ?? '—')} → ${this.label(x['to'])} (${x['reason']})`;
      case 'missing_data': return `Faltan: ${(x['fields'] as string[]).join(', ')}`;
      case 'missing_data_requested': return `Se pidió al cliente: ${(x['fields'] as string[]).join(', ')}`;
      case 'edited': return 'Datos editados: ' + Object.keys(x['changes']).map((k) => LABEL[k] ?? k).join(', ');
      case 'owner_action': return `Acción tuya: ${x['action'] === 'retry_dropi' ? 'reintentar en Dropi' : x['action']}${x['note'] ? ' (' + x['note'] + ')' : ''}`;
      case 'dropi_status': return `Dropi: ${x['status']}`;
      case 'office_reminder': return `Recordatorio de recogida ${x['n']} enviado`;
      case 'reminder_sent': return `Recordatorio ${x['step']} enviado`;
      case 'customer_message': return `Cliente: “${x['text']}”`;
      case 'ack_sent': return x['kind'] === 'confirm' ? 'Agradecimiento por confirmar enviado' : 'Aviso de cancelación enviado';
      case 'notice_sent': return `Aviso enviado: ${this.noticeLabel[x['template']] ?? x['template']}${x['reason'] ? ' (' + x['reason'] + ')' : ''}`;
      case 'notice_failed': return `No se pudo enviar aviso: ${x['template'] ?? ''}`;
      case 'whatsapp_send_failed': return `Falló WhatsApp: ${x['error']}`;
      case 'tool_call': return `Usó ${x['tool']}${x['summary'] ? ' · ' + x['summary'] : ''}`;
      case 'dropi_linked': return `Vinculado al pedido ${x['dropi_id']} de Dropi (${x['status']})`;
      case 'dropi_created': return `Creado en Dropi: ${x['dropi_id']}`;
      case 'dropi_create_failed': return `Dropi no creó el pedido${x['kind'] === 'transient' ? ' (sin respuesta tras ' + x['attempts'] + ' intentos)' : ''}: ${x['detail'] || x['error']}`;
      case 'dropi_create_retry': return `Dropi no respondió (intento ${x['attempt']} de ${x['max']}); se reintenta a las ${this.hhmm(x['retry_after'])}`;
      case 'risk_warning': return String(x['message']);
      case 'dropi_auth_failed': return 'Dropi rechazó la sesión: reconecta en Integraciones';
      case 'dropi_needs_confirmation': return 'Falta confirmarlo en Dropi';
      case 'handoff': return `El asistente te lo pasó: ${x['reason']}`;
      case 'chat_answered': return 'El asistente respondió al cliente';
      case 'city_unrecognized': return `Dropi no conoce la ciudad «${x['city']}»: se le pidió el municipio al cliente`;
      case 'followup_resent': return `Sin respuesta del cliente: se reenvió el aviso (${x['n']})`;
      case 'followup_alert': return `${x['stage']} h sin respuesta del cliente: alerta al dueño para que lo llame`;
      case 'assistant_failed': return `El asistente falló: ${x['error']}`;
      default: return e.type;
    }
  }
}
