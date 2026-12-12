/**
 * Chat inbox ("Chats"): conversations from /api/conversations, one thread per phone, refreshed
 * every 8 s. Free text is only offered while the 24 h WhatsApp window is open; outside it the
 * owner sends approved templates from the order page.
 */

import { Component, OnDestroy, OnInit, computed, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { ActivatedRoute, Router, RouterLink } from '@angular/router';
import { Api, ChatMessage, Conversation, OrderDetail, Thread } from '../api';
import { Icon } from '../icon';
import { ToolTrace } from '../tool-trace';
import { TrafficDot, TrafficFilter, TrafficFilterValue } from '../traffic';
import { STATUS_LABEL, ago, copy, fullDate, guide, initials, money, nextStep, phone as fmtPhone, productLabel, properName, tone } from '../ui';

type Item = { kind: 'day'; label: string; key: string } | { kind: 'msg'; m: ChatMessage };

const STATE: Record<string, string> = { sent: 'enviado', delivered: 'entregado', read: 'leído' };

@Component({
  selector: 'app-inbox',
  imports: [FormsModule, RouterLink, Icon, ToolTrace, TrafficDot, TrafficFilter],
  template: `
    <div class="ws" [class.has-chat]="!!phone()">
      <!-- Conversation list -->
      <section class="cl" aria-label="Conversaciones">
        <header class="cl-head">
          <h1>Chats</h1>
          @if (unreadTotal()) { <span class="unread" [attr.aria-label]="unreadTotal() + ' sin leer'">{{ unreadTotal() }}</span> }
        </header>
        <div class="cl-search">
          <label class="search">
            <app-icon name="search" [size]="15" />
            <input type="search" placeholder="Buscar por nombre, teléfono o pedido" aria-label="Buscar conversación" autocomplete="off"
              [ngModel]="query()" (ngModelChange)="query.set($event)" />
          </label>
        </div>
        <div class="cl-filter"><app-traffic-filter [(value)]="traffic" [counts]="trafficCounts()" /></div>
        <div class="cl-body">
          @if (convsFailed()) {
            <div class="empty-state" role="alert">
              <b>No se pudieron cargar los chats</b>
              <span>Revisa la conexión e inténtalo de nuevo.</span>
              <button type="button" class="btn sm primary" (click)="refresh()">Reintentar</button>
            </div>
          } @else if (convs() === null) {
            @for (i of [1, 2, 3, 4, 5, 6]; track i) { <span class="skel row" style="height:62px"></span> }
          } @else if (!convs()!.length) {
            <div class="empty-state"><b>Sin conversaciones todavía</b><span>Cuando un cliente escriba por WhatsApp aparecerá aquí.</span></div>
          } @else {
            @for (c of filtered(); track c.phone) {
              <a class="row" [class.sel]="phone() === digits(c.phone)" [routerLink]="['/chats', digits(c.phone)]"
                [attr.aria-current]="phone() === digits(c.phone) ? 'true' : null">
                <span class="avatar t-{{ tone(c.order_status) }}">{{ initials(c.customer_name ?? c.phone) }}</span>
                <span class="rb">
                  <span class="r1">
                    <span class="nm" [class.strong]="c.unread">{{ c.customer_name ? name(c.customer_name) : fmtPhone(c.phone) }}</span>
                    <span class="when" [title]="fullDate(c.last_at)">{{ ago(c.last_at) }}</span>
                  </span>
                  <span class="r2">
                    <span class="lm" [class.strong]="c.unread">{{ c.last_direction === 'outbound' ? 'Tú: ' : '' }}{{ c.last_message }}</span>
                    @if (c.unread) { <span class="unread" [attr.aria-label]="c.unread + ' sin leer'">{{ c.unread }}</span> }
                  </span>
                  @if (c.order_name) {
                    <span class="r3">
                      <span class="mono sub xs">{{ c.order_name }}</span>
                      @if (c.order_status) { <span class="pill sm t-{{ tone(c.order_status) }}">{{ label(c.order_status) }}</span> }
                      <app-traffic [level]="c.order_traffic" />
                    </span>
                  }
                </span>
              </a>
            } @empty {
              <div class="empty-state"><b>Sin resultados</b><span>Ninguna conversación coincide con “{{ query() }}”.</span></div>
            }
          }
        </div>
      </section>

      <!-- Chat -->
      <section class="cv" aria-label="Conversación">
        @if (!phone()) {
          <div class="empty-state only-desk" style="flex:1;justify-content:center"><app-icon name="chat" [size]="28" /><b>Elige una conversación</b></div>
        } @else if (thread(); as t) {
          <header class="cv-head">
            <a class="icon-btn back" routerLink="/chats" aria-label="Volver a chats"><app-icon name="back" [size]="18" /></a>
            <span class="avatar t-{{ tone(latest()?.status) }}">{{ initials(t.customer_name ?? t.phone) }}</span>
            <div class="hn">
              <span class="title">{{ t.customer_name ? name(t.customer_name) : fmtPhone(t.phone) }}</span>
              <span class="copy sub xs">
                <span class="mono ph">{{ fmtPhone(t.phone) }}</span>
                <button type="button" aria-label="Copiar teléfono" (click)="doCopy('phone', t.phone)">
                  <app-icon [name]="copied() === 'phone' ? 'check' : 'copy'" [size]="13" />
                </button>
              </span>
            </div>
            <a class="icon-btn" [href]="'tel:' + t.phone" aria-label="Llamar"><app-icon name="phone" [size]="16" /></a>
            @if (t.orders.length) {
              <button type="button" class="ctx-toggle" [attr.aria-expanded]="ctxOpen()" (click)="ctxOpen.set(!ctxOpen())">
                <app-icon name="box" [size]="15" /> Pedido
              </button>
            }
          </header>

          <div class="msgs" aria-live="polite">
            @for (it of items(); track it.kind === 'day' ? it.key : it.m.id) {
              @if (it.kind === 'day') {
                <div class="day"><span>{{ it.label }}</span></div>
              } @else {
                <div class="bubble {{ it.m.direction }}">
                  @if (it.m.template) { <span class="tpl">Plantilla</span> }
                  <div class="bt" style="white-space:pre-wrap">{{ it.m.body }}</div>
                  <small>{{ time(it.m.created_at) }}@if (it.m.direction === 'outbound') { · {{ state(it.m.status) }} }</small>
                </div>
              }
            } @empty {
              <p class="sub" style="text-align:center;padding:24px">Aún no hay mensajes.</p>
            }
          </div>

          <div class="composer">
            @if (t.window_open) {
              @if (t.window_closes_at) { <p class="win sub xs">La ventana cierra {{ closes(t.window_closes_at) }}.</p> }
              @if (unanswered(t)) {
                <div class="reanswer">
                  <span class="sub xs">El último mensaje del cliente no tiene respuesta.</span>
                  <button type="button" class="btn sm" [disabled]="reanswering()" (click)="reanswer()">
                    {{ reanswering() ? 'Enviando al asistente…' : 'Volver a responder' }}
                  </button>
                </div>
              }
              <form class="compose" (ngSubmit)="send()">
                <textarea #ta name="text" rows="1" placeholder="Escribe una respuesta" aria-label="Mensaje" [(ngModel)]="text"
                  (input)="grow(ta)" (keydown.enter)="onEnter($event)"></textarea>
                <button class="primary icon-only" type="submit" [disabled]="!text.trim() || sending()" aria-label="Enviar"><app-icon name="send" [size]="16" /></button>
              </form>
            } @else {
              <div class="note closed">
                <p>Pasaron más de 24 h desde el último mensaje del cliente. Solo puedes enviar plantillas aprobadas desde el pedido.</p>
                @if (latest(); as o) {
                  <a class="btn sm" routerLink="/pedidos" [queryParams]="{ id: o.id }">Ir al pedido <app-icon name="arrow-right" [size]="14" /></a>
                }
              </div>
            }
            @if (error()) { <p class="err xs">{{ error() }}</p> }
          </div>
        } @else {
          <header class="cv-head">
            <a class="icon-btn back" routerLink="/chats" aria-label="Volver a chats"><app-icon name="back" [size]="18" /></a>
            <span class="skel" style="width:32px;height:32px"></span>
            <div class="hn"><span class="skel line" style="width:140px"></span><span class="skel line" style="width:100px"></span></div>
          </header>
          <div class="msgs">
            <span class="skel" style="align-self:flex-start;height:44px;width:55%"></span>
            <span class="skel" style="align-self:flex-end;height:56px;width:62%"></span>
            <span class="skel" style="align-self:flex-start;height:36px;width:40%"></span>
            <span class="skel" style="align-self:flex-end;height:44px;width:50%"></span>
          </div>
          <div class="composer"><span class="skel" style="height:34px"></span></div>
        }
      </section>

      <!-- Context -->
      @if (phone()) {
        <aside class="cx" [class.open]="ctxOpen()" aria-label="Pedido">
          <header class="cx-head">
            <span class="section-label">Pedido</span>
            <button type="button" class="icon-btn only-sheet" aria-label="Cerrar pedido" (click)="ctxOpen.set(false)"><app-icon name="x" [size]="16" /></button>
          </header>
          <div class="cx-body">
            @if (thread() === null || (latest() && order() === null)) {
              <span class="skel line" style="width:50%"></span>
              <span class="skel row"></span>
              <span class="skel row" style="height:120px"></span>
            } @else if (!latest()) {
              <div class="empty-state"><b>Sin pedidos</b><span>Este cliente aún no tiene pedidos.</span></div>
            } @else if (order(); as o) {
              <div class="card od">
                <div class="od-top">
                  <a class="mono" routerLink="/pedidos" [queryParams]="{ id: o.id }">{{ o.shopify_name }}</a>
                  <span class="pill t-{{ tone(o.status) }}">{{ label(o.status) }}</span>
                  <b class="mono">{{ money(o.total) }}</b>
                </div>
                <div><app-traffic [level]="o.traffic" [reason]="o.traffic_reason" /></div>
                <div class="kv">
                  <div><span>Producto</span><b>{{ productLabel(o) }} · {{ o.quantity }} uds</b></div>
                  <div><span>Ciudad</span><b>{{ place(o) }}</b></div>
                  <div class="wide">
                    <span>Dirección</span>
                    <b class="copy">{{ addr(o) }}
                      @if (addr(o) !== '—') {
                        <button type="button" aria-label="Copiar dirección" (click)="doCopy('addr', addr(o))"><app-icon [name]="copied() === 'addr' ? 'check' : 'copy'" [size]="13" /></button>
                      }
                    </b>
                  </div>
                  <div class="wide">
                    <span>Guía{{ o.carrier ? ' · ' + o.carrier : '' }}</span>
                    <b class="copy">
                      <span class="mono">{{ guide(o.tracking_code) }}</span>
                      @if (o.tracking_code) {
                        <button type="button" aria-label="Copiar guía" (click)="doCopy('guide', o.tracking_code)"><app-icon [name]="copied() === 'guide' ? 'check' : 'copy'" [size]="13" /></button>
                      }
                    </b>
                  </div>
                </div>
              </div>

              @if (next(); as n) {
                <span class="section-label">Siguiente paso</span>
                <div class="next t-{{ n.tone }}">
                  <div class="next-row"><span>Qué pasó</span><span>{{ n.what }}</span></div>
                  <div class="next-row"><span>Sugerencia</span><span>{{ n.suggest }}</span></div>
                  @if (n.action === 'notice' || n.action === 'edit') {
                    <div class="next-foot"><a class="btn primary" routerLink="/pedidos" [queryParams]="{ id: o.id }">{{ n.cta }}</a></div>
                  } @else if (n.action === 'external') {
                    <div class="next-foot"><a class="btn primary" [href]="n.href" target="_blank" rel="noopener">{{ n.cta }}<app-icon name="external" [size]="15" /></a></div>
                  } @else if (n.action === 'confirm') {
                    <div class="next-foot"><button type="button" class="primary" [disabled]="busy()" (click)="confirmOrder(o.id)">{{ n.cta }}</button></div>
                  }
                </div>
              }
              @if (hasTools()) {
                <span class="section-label">Actividad del asistente</span>
                <app-tool-trace [events]="o.events" [limit]="5" />
              }
              @if (ctxError()) { <p class="err xs">{{ ctxError() }}</p> }
            } @else {
              <div class="empty-state"><b>No se pudo cargar el pedido</b></div>
            }

            @if (others().length) {
              <span class="section-label">Otros pedidos</span>
              <div class="card rows others">
                @for (o of others(); track o.id) {
                  <a class="orow" routerLink="/pedidos" [queryParams]="{ id: o.id }">
                    <span class="mono">{{ o.name }}</span>
                    <span class="sub xs mono" style="margin-left:auto">{{ money(o.total) }}</span>
                    <span class="pill sm t-{{ tone(o.status) }}">{{ label(o.status) }}</span>
                    <app-traffic [level]="o.traffic" [label]="false" />
                  </a>
                }
              </div>
            }
          </div>
        </aside>
      }
    </div>
  `,
  styles: [`
    :host { display: block; }
    .ws { display: flex; height: calc(100dvh - var(--tabbar) - env(safe-area-inset-bottom)); background: var(--bg); min-width: 0; }
    .cl, .cv, .cx { min-width: 0; display: flex; flex-direction: column; background: var(--card); }
    .cl { flex: 1; }
    .cv { flex: 1; display: none; background: var(--bg); }
    .has-chat .cl { display: none; }
    .has-chat .cv { display: flex; }
    .cx { display: none; }
    .cx.open { display: flex; position: fixed; inset: 0; z-index: 30; background: var(--bg); }

    /* List */
    .cl-head { display: flex; align-items: center; gap: 8px; padding: 14px 16px 8px }
    .cl-search { padding: 0 12px 10px; border-bottom: 1px solid var(--line); }
    .cl-search .search { max-width: none; width: 100%; }
    .cl-filter { padding: 8px 12px; border-bottom: 1px solid var(--line); }
    .cl-body { flex: 1; overflow-y: auto; display: flex; flex-direction: column; padding: 6px; gap: 2px; }
    .cl-body > * { flex-shrink: 0; }
    .row { display: flex; gap: 10px; align-items: flex-start; padding: 10px; border-radius: 8px; color: var(--ink); font-weight: 400; min-width: 0; }
    .row:hover { background: var(--hover); color: var(--ink); }
    .row.sel { background: var(--raised); box-shadow: inset 2px 0 0 var(--accent); }
    .rb { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px }
    .r1, .r2, .r3 { display: flex; align-items: center; gap: 8px; min-width: 0; }
    .nm { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 500; }
    .when { flex-shrink: 0; font-size: 11.5px; color: var(--muted) }
    .lm { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted); font-size: 12.5px; }
    .strong { color: var(--ink); font-weight: 600 }
    .pill.sm { font-size: 11px; padding: 1px 8px 1px 7px; }

    /* Chat */
    .cv-head { display: flex; align-items: center; gap: 10px; padding: 10px 14px; border-bottom: 1px solid var(--line); background: var(--card); flex-shrink: 0; }
    .hn { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 1px; }
    .ph { white-space: nowrap; }
    .hn .title { overflow: hidden; text-overflow: ellipsis; white-space: nowrap }
    .msgs { flex: 1; overflow-y: auto; padding: 14px; display: flex; flex-direction: column; gap: 6px; background: var(--bg); min-height: 0; }
    .day { display: flex; justify-content: center; margin: 8px 0 2px }
    .day span { font-size: 11.5px; color: var(--muted); background: var(--card); border: 1px solid var(--line); border-radius: 99px; padding: 2px 10px; }
    .bubble { max-width: min(78%, 560px); overflow-wrap: anywhere; }
    .msgs > *, .cx-body > * { flex-shrink: 0; }
    .bubble small { text-align: right; }
    .tpl { display: inline-block; font-size: 10.5px; font-weight: 500; text-transform: uppercase; letter-spacing: .05em; color: var(--muted); border: 1px solid var(--line-strong); border-radius: 4px; padding: 0 5px; margin-bottom: 4px; }
    .composer { background: var(--card); border-top: 1px solid var(--line); padding: 10px 12px; display: flex; flex-direction: column; gap: 6px; flex-shrink: 0; }
    .compose { display: flex; gap: 8px; align-items: flex-end; padding: 0; border: 0; }
    .reanswer { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
    .compose textarea { resize: none; max-height: 112px; min-height: 34px; overflow-y: auto; }
    .closed { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; }
    .closed p { flex: 1 1 260px; }

    /* Context */
    .cx-head { display: flex; align-items: center; justify-content: space-between; padding: 12px 16px; border-bottom: 1px solid var(--line); background: var(--card); flex-shrink: 0; }
    .cx-body { flex: 1; overflow-y: auto; padding: 14px 16px 20px; display: flex; flex-direction: column; gap: 10px; }
    .od { display: flex; flex-direction: column; gap: 12px; }
    .od-top { display: flex; align-items: center; gap: 8px; }
    .od-top a { font-size: 15px; font-weight: 600; }
    .od-top b { margin-left: auto; font-weight: 500; }
    .next-row { grid-template-columns: 82px minmax(0, 1fr); }
    .next-row > span:last-child { overflow-wrap: anywhere; }
    .others .orow { display: flex; align-items: center; gap: 10px; padding: 10px 14px; color: var(--ink); font-weight: 400; }
    .kv b { display: flex; align-items: center; gap: 4px; flex-wrap: wrap; }

    @media (max-width: 1023px) { .only-sheet { display: inline-flex; } }
    @media (min-width: 1024px) {
      .ws { height: 100vh; }
      .cl { flex: 0 0 340px; display: flex !important; border-right: 1px solid var(--line); }
      .cv { display: flex !important; }
      .back, .only-sheet { display: none !important; }
      .cx.open { position: static; inset: auto; z-index: auto; flex: 0 0 340px; border-left: 1px solid var(--line); background: var(--card); }
    }
    @media (min-width: 1280px) {
      .cx { display: flex; flex: 0 0 340px; border-left: 1px solid var(--line); background: var(--card); }
      .ctx-toggle { display: none; }
    }
  `],
})
export class Inbox implements OnInit, OnDestroy {
  private api = inject(Api);
  private route = inject(ActivatedRoute);
  private router = inject(Router);
  protected tone = tone;
  protected initials = initials;
  protected fmtPhone = fmtPhone;
  protected fullDate = fullDate;
  protected ago = ago;
  protected guide = guide;
  protected money = money;
  protected productLabel = productLabel;

  convs = signal<Conversation[] | null>(null);
  convsFailed = signal(false);
  thread = signal<Thread | null>(null);
  order = signal<OrderDetail | null>(null);
  phone = signal<string | null>(null);
  query = signal('');
  traffic = signal<TrafficFilterValue>('');
  sending = signal(false);
  busy = signal(false);
  reanswering = signal(false);
  reanswered = signal(false);
  error = signal('');
  ctxError = signal('');
  ctxOpen = signal(false);
  copied = signal('');
  text = '';
  private timer?: ReturnType<typeof setInterval>;

  unreadTotal = computed(() => (this.convs() ?? []).reduce((n, c) => n + (c.unread || 0), 0));
  trafficCounts = computed(() => {
    const out: Record<string, number> = { green: 0, yellow: 0, red: 0 };
    for (const c of this.convs() ?? []) if (c.order_traffic) out[c.order_traffic]++;
    return out;
  });
  filtered = computed(() => {
    const q = this.query().trim().toLowerCase();
    const t = this.traffic();
    const list = (this.convs() ?? []).filter((c) => !t || c.order_traffic === t);
    if (!q) return list;
    const qd = q.replace(/\D/g, '');
    const qn = q.replace('#', '');
    return list.filter((c) =>
      (c.customer_name ?? '').toLowerCase().includes(q) ||
      (qd.length > 0 && c.phone.replace(/\D/g, '').includes(qd)) ||
      (qn.length > 0 && (c.order_name ?? '').toLowerCase().replace('#', '').includes(qn)));
  });
  latest = computed(() => {
    const os = this.thread()?.orders ?? [];
    return os.length ? os.reduce((a, b) => (b.id > a.id ? b : a)) : null;
  });
  others = computed(() => {
    const l = this.latest();
    return (this.thread()?.orders ?? []).filter((o) => o.id !== l?.id).sort((a, b) => b.id - a.id);
  });
  next = computed(() => { const o = this.order(); return o ? nextStep(o, o.events) : null; });
  hasTools = computed(() => !!this.order()?.events.some((e) => e.type === 'tool_call'));
  items = computed<Item[]>(() => {
    const out: Item[] = [];
    let last = '';
    for (const m of this.thread()?.messages ?? []) {
      const k = dayKey(m.created_at);
      if (k !== last) { out.push({ kind: 'day', label: dayLabel(m.created_at), key: 'd' + k }); last = k; }
      out.push({ kind: 'msg', m });
    }
    return out;
  });

  ngOnInit() {
    this.route.paramMap.subscribe((p) => {
      this.phone.set(p.get('phone'));
      this.thread.set(null);
      this.order.set(null);
      this.ctxOpen.set(false);
      this.ctxError.set('');
      this.error.set('');
      this.refresh();
    });
    this.timer = setInterval(() => this.refresh(), 8000);
  }
  ngOnDestroy() { clearInterval(this.timer); }

  label(s: string) { return STATUS_LABEL[s] ?? s; }
  digits(p: string) { return p.replace('+', ''); }
  name(n: string) { return properName(n); }
  state(s: string) { return STATE[s] ?? s; }
  time(iso: string) { return new Date(iso).toLocaleTimeString('es-CO', { hour: '2-digit', minute: '2-digit' }); }
  place(o: OrderDetail) { return [o.city, o.department].filter(Boolean).join(', ') || '—'; }
  addr(o: OrderDetail) { return [o.address1, o.address2].filter(Boolean).join(', ') || '—'; }

  closes(iso: string) {
    const mins = Math.round((new Date(iso).getTime() - Date.now()) / 60000);
    const a = Math.abs(mins);
    const span = a < 60 ? `${a} min` : a < 1440 ? `${Math.floor(a / 60)} h${a % 60 ? ' ' + (a % 60) + ' min' : ''}` : `${Math.floor(a / 1440)} d`;
    return mins >= 0 ? `en ${span}` : `hace ${span}`;
  }

  async doCopy(key: string, v: string) {
    if (await copy(v)) { this.copied.set(key); setTimeout(() => this.copied.set(''), 1500); }
  }

  refresh() {
    this.api.conversations().subscribe({
      next: (c) => { this.convs.set(c); this.convsFailed.set(false); },
      error: () => { if (this.convs() === null) this.convsFailed.set(true); },
    });
    const phone = this.phone();
    if (!phone) return;
    this.api.thread(phone).subscribe({
      next: (t) => {
        if (this.phone() !== phone) return;
        const before = this.thread()?.messages.length ?? 0;
        this.thread.set(t);
        if (t.messages.some((m) => m.direction === 'inbound')) this.api.markRead(phone).subscribe();
        if (t.messages.length !== before) setTimeout(() => this.scroll());
        this.loadOrder();
      },
      error: () => this.router.navigateByUrl('/chats'),
    });
  }

  private loadOrder() {
    const o = this.latest();
    if (!o) { this.order.set(null); return; }
    const phone = this.phone();
    this.api.order(o.id).subscribe({
      next: (d) => { if (this.phone() === phone) this.order.set(d); },
      error: () => { /* keep the previous order on screen */ },
    });
  }

  confirmOrder(id: number) {
    if (!window.confirm('¿Confirmar este pedido?')) return;
    this.busy.set(true);
    this.ctxError.set('');
    this.api.action(id, 'confirm').subscribe({
      next: () => { this.busy.set(false); this.refresh(); },
      error: (e) => { this.busy.set(false); this.ctxError.set(e.error?.detail ?? 'No se pudo confirmar'); },
    });
  }

  grow(ta: HTMLTextAreaElement) {
    ta.style.height = 'auto';
    ta.style.height = Math.min(ta.scrollHeight + 2, 112) + 'px';
  }

  onEnter(e: Event) {
    if ((e as KeyboardEvent).shiftKey) return;
    e.preventDefault();
    this.send();
  }

  unanswered(t: { messages: { direction: string }[] }) {
    const last = t.messages[t.messages.length - 1];
    return !!last && last.direction === 'inbound' && !this.reanswered();
  }

  reanswer() {
    const phone = this.phone();
    if (!phone || this.reanswering()) return;
    this.reanswering.set(true);
    this.error.set('');
    this.api.reanswer(phone).subscribe({
      next: () => {
        this.reanswering.set(false);
        this.reanswered.set(true);
        setTimeout(() => { this.reanswered.set(false); this.refresh(); }, 15000);
      },
      error: (e) => { this.reanswering.set(false); this.error.set(e.error?.detail ?? 'No se pudo reenviar al asistente'); },
    });
  }

  send() {
    const phone = this.phone();
    if (!phone || !this.text.trim() || this.sending()) return;
    this.sending.set(true);
    this.error.set('');
    this.api.send(phone, this.text.trim()).subscribe({
      next: () => {
        this.text = '';
        this.sending.set(false);
        const ta = document.querySelector<HTMLTextAreaElement>('.compose textarea');
        if (ta) ta.style.height = 'auto';
        this.refresh();
      },
      error: (e) => { this.sending.set(false); this.error.set(e.error?.detail ?? 'No se pudo enviar'); },
    });
  }

  private scroll() {
    const box = document.querySelector('.msgs');
    if (box) box.scrollTop = box.scrollHeight;
  }
}

function dayKey(iso: string) {
  const d = new Date(iso);
  return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
}

function dayLabel(iso: string) {
  const d = new Date(iso);
  const now = new Date();
  const diff = Math.round((new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime() - new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()) / 86400000);
  if (diff === 0) return 'Hoy';
  if (diff === 1) return 'Ayer';
  return d.toLocaleDateString('es-CO', { weekday: 'short', day: 'numeric', month: 'short' }).replace(/[.,]/g, '');
}
