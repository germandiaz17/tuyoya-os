/**
 * Demo panel (route /demo, only linked in DEMO_MODE): the guided 8-step script of the order
 * lifecycle, each step calling /api/demo/* and showing the events, WhatsApp messages and Dropi MCP
 * calls it produced. State is re-read every 4 s while the tab is visible and idle. The current
 * step and order survive reloads through localStorage. Below, the "Funciones nuevas" group: one button per
 * newer feature (POST /api/demo/scenarios), independent of the script. Nothing here reaches Meta or the real Dropi.
 */

import { Component, OnDestroy, OnInit, computed, inject, signal } from '@angular/core';
import { NgTemplateOutlet } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { Observable } from 'rxjs';
import { RouterLink } from '@angular/router';
import { Api, DemoCall, DemoFeature, DemoScenario, DemoState, DemoStep, OrderEvent, Thread } from '../api';
import { Icon } from '../icon';
import { Theme } from '../theme';
import { ToolTrace } from '../tool-trace';
import { TrafficDot } from '../traffic';
import { ago, dropiNote, fullDate, money, phone as fmtPhone, properName, statusLabel, tone } from '../ui';

const ORDER_KEY = 'tuyos_demo_order';
const STEP_KEY = 'tuyos_demo_step';

/** One step of the guided demo: what happens, and the button that triggers it. */
interface Script { title: string; hint: string; cta: string; }
/** The 8-step script, in order; step N unlocks after step N-1 ran. */
const SCRIPT: Script[] = [
  { title: 'Llega un pedido de la tienda', hint: 'Shopify avisa del pedido; TuyOS lo valida, revisa el riesgo y pide confirmación por WhatsApp.', cta: 'Crear pedido' },
  { title: 'El cliente confirma por WhatsApp', hint: 'El cliente responde «Sí, confirmo» en el chat simulado.', cta: 'Confirmar como cliente' },
  { title: 'TuyOS lo crea en Dropi (MCP)', hint: 'El worker consulta y crea el pedido en Dropi con las herramientas del MCP.', cta: 'Enviar confirmados a Dropi' },
  { title: 'Dropi genera la guía', hint: 'Dropi pasa a GUIA GENERADA y TuyOS avisa al cliente que salió despachado.', cta: 'Simular GUIA GENERADA' },
  { title: 'En tránsito', hint: 'La transportadora recoge el paquete.', cta: 'Simular EN TRANSITO' },
  { title: 'Novedad en la entrega', hint: 'La transportadora reporta «Dirección no encontrada»; TuyOS avisa al cliente.', cta: 'Simular NOVEDAD' },
  { title: 'El cliente responde', hint: 'El cliente dice que mañana está en casa; TuyOS sugiere reofrecer.', cta: 'Responder como cliente' },
  { title: 'Entregado', hint: 'Dropi marca el pedido como entregado.', cta: 'Simular ENTREGADO' },
];
const SCENARIOS: { key: DemoScenario; label: string }[] = [
  { key: 'normal', label: 'Normal' },
  { key: 'riesgoso', label: 'Cliente riesgoso (R3)' },
  { key: 'faltan_datos', label: 'Faltan datos' },
  { key: 'shopify_sube', label: 'Shopify ya lo subió a Dropi' },
];
const QUICK = ['Sí, confirmo', 'Cancelar', '¿Cuándo llega?'];

/** A scenario of the "Funciones nuevas" group: what it shows and where to look afterwards. */
interface Feature { key: DemoFeature; title: string; shows: string; look: string; cta: string; link: string; order?: boolean; }
const FEATURES: Feature[] = [
  { key: 'dropi_rechaza', title: 'Dropi rechaza el pedido', cta: 'Simular rechazo', link: '/pedidos', order: true,
    shows: 'Dropi responde «core rejected the request»: TuyOS reintenta solo (a los 2 y a los 10 min; la demo adelanta la espera) y al tercer rechazo deja el pedido en excepción con el detalle completo.',
    look: 'Pedidos → el pedido → Historial MCP; luego pulsa «Reintentar en Dropi» y envía los confirmados a Dropi (abajo): esta vez Dropi lo acepta.' },
  { key: 'ciudad', title: 'Ciudad que Dropi no reconoce', cta: 'Crear los dos pedidos', link: '/pedidos', order: true,
    shows: 'Un pedido con «Cali Valle» se limpia y Dropi lo reconoce como CALI (no se bloquea). Otro con un municipio que Dropi no tiene queda en «faltan datos» y TuyOS le pide la ciudad al cliente.',
    look: 'Pedidos → el pedido que faltan datos → Historial; la tabla de Dropi (abajo) muestra CALI; Chats → mensaje al cliente.' },
  { key: 'talla_color', title: 'Talla y color', cta: 'Crear pedido de polo', link: '/pedidos', order: true,
    shows: 'Un polo con variante «M / Verde Militar»: el mensaje de confirmación la muestra y create_order viaja a Dropi con el variation_id de esa talla y color.',
    look: 'Chats → mensaje de confirmación; Pedidos → Historial MCP → create_order (products.variation_id).' },
  { key: 'palabras_naturales', title: 'Confirmación con palabras naturales', cta: 'Responder «Así es mi pedido tal cual»', link: '/chats', order: true,
    shows: 'El cliente no toca el botón: escribe «Así es mi pedido tal cual» y TuyOS lo entiende como un sí, sin asistente de IA.',
    look: 'Chats → la conversación; Pedidos → el pedido pasa a Confirmado.' },
  { key: 'novedad_sin_respuesta', title: 'Novedad sin respuesta', cta: 'Simular 25 h y 49 h sin respuesta', link: '/pedidos', order: true,
    shows: 'Dos pedidos con novedad cuyo aviso nadie contestó: a las 24 h TuyOS reenvía la plantilla; a las 48 h deja la alerta para que llames al cliente (la demo envejece el aviso y corre el seguimiento real).',
    look: 'Pedidos → el pedido (Historial: «reenvió el aviso» y «alerta al dueño»); Chats → plantilla reenviada.' },
  { key: 'mensaje_sin_respuesta', title: 'Mensaje sin respuesta', cta: 'Crear mensaje sin responder', link: '/chats',
    shows: 'Un cliente escribió y el asistente no contestó. En la conversación aparece «Volver a responder».',
    look: 'Chats → la conversación con mensaje sin leer → botón «Volver a responder».' },
  { key: 'integracion_caida', title: 'Integración caída', cta: 'Quitar el crédito de Anthropic', link: '/integraciones',
    shows: 'El asistente falla por falta de crédito: la tarjeta de Anthropic se pone en rojo («Sin crédito en la API de Anthropic») y sale el aviso rojo arriba.',
    look: 'Integraciones (tarjeta roja) y el banner de arriba. Pulsa «Restablecer» para volver a verde.' },
];


@Component({
  selector: 'app-demo',
  imports: [FormsModule, NgTemplateOutlet, RouterLink, Icon, ToolTrace, TrafficDot],
  styles: [`
    :host { display: block; }
    .lead { max-width: 680px; color: var(--muted); font-size: 13.5px; }
    .zone { display: flex; flex-direction: column; gap: 12px; }
    .cols { display: grid; gap: 16px; grid-template-columns: minmax(0, 1fr); }
    @media (min-width: 1100px) { .cols { grid-template-columns: minmax(0, 1.1fr) minmax(0, 1fr); } .cols .wide { grid-column: 1 / -1; } }
    .steps { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; }
    .step { display: grid; grid-template-columns: 28px minmax(0, 1fr); gap: 4px 10px; padding: 12px 14px; border-bottom: 1px solid var(--line); }
    .step:last-child { border-bottom: 0; }
    .step.cur { background: var(--raised); }
    .step.lock { opacity: .55; }
    .num { width: 26px; height: 26px; border-radius: 13px; display: flex; align-items: center; justify-content: center; font: 600 12px 'Geist Mono', monospace; background: var(--gray-bg); color: var(--muted); }
    .step.done .num { background: var(--green-bg); color: var(--green); }
    .step.cur .num { background: var(--accent); color: var(--on-accent); }
    .sb { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
    .sb h3 { font-size: 14px; }
    .row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
    .res { display: flex; flex-direction: column; gap: 6px; }
    .calls { list-style: none; margin: 0; padding: 0; }
    .calls li { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 2px 8px; padding: 7px 12px; align-items: center; }
    .calls .sum { grid-column: 1 / -1; font-size: 12px; overflow-wrap: anywhere; }
    .spin { width: 14px; height: 14px; border: 2px solid var(--line-strong); border-top-color: var(--accent); border-radius: 50%; animation: sp .7s linear infinite; display: inline-block; }
    @keyframes sp { to { transform: rotate(360deg); } }
    .msgs.box { max-height: 280px; min-height: 120px; border: 1px solid var(--line); border-radius: 8px; }
    .compose { display: flex; gap: 8px; }
    .compose input { flex: 1; }
    .sel { min-width: 150px; }
    td select { min-width: 150px; }
    .tbl { min-width: 760px; }
    .tbl tbody tr { cursor: default; }
    .foot { display: flex; gap: 8px; flex-wrap: wrap; }
    .feats { list-style: none; margin: 0; padding: 0; display: grid; gap: 12px; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); }
    .feat { display: flex; flex-direction: column; gap: 8px; }
    .feat h3 { font-size: 14px; }
    .feat .look { font-size: 12.5px; }
    .feat .out { border-top: 1px solid var(--line); padding-top: 8px; display: flex; flex-direction: column; gap: 6px; }
    .flash { position: sticky; top: 44px; z-index: 15; }
    @media (max-width: 639px) { .row button, .foot button { flex: 1 1 100%; min-height: 40px; } .sel { width: 100%; } .compose { flex-wrap: wrap; } .compose button { flex: 1 1 100%; } }
  `],
  template: `
    <main class="page">
      <header class="top bar">
        <div>
          <h1>Demo</h1>
          <small>Recorre el flujo completo con datos de ejemplo</small>
        </div>
        <div class="top-actions">
          <button class="icon-btn only-mobile" [attr.aria-label]="theme.current() === 'dark' ? 'Tema claro' : 'Tema oscuro'" (click)="theme.toggle()">
            <app-icon [name]="theme.current() === 'dark' ? 'sun' : 'moon'" [size]="17" />
          </button>
        </div>
      </header>

      <p class="lead">Cada paso usa el código real de TuyOS: lo único simulado es la tienda, WhatsApp y la escritura en Dropi. Las llamadas al MCP de Dropi quedan registradas abajo.</p>

      @if (flash(); as f) { <p class="toast flash" [class.err]="f.err" role="status">{{ f.text }}</p> }

      <div class="cols">
        <section class="zone" aria-label="Guion">
          <div class="sec-head"><h2>1 · Guion en 8 pasos</h2></div>
          <ol class="card steps">
            @for (s of script; track $index) {
              <li class="step" [class.done]="$index < doneCount()" [class.cur]="$index === doneCount()" [class.lock]="$index > doneCount()">
                <span class="num">@if ($index < doneCount()) { <app-icon name="check" [size]="13" [stroke]="2.6" /> } @else { {{ $index + 1 }} }</span>
                <div class="sb">
                  <h3>{{ s.title }}</h3>
                  <span class="sub">{{ s.hint }}</span>
                  @if ($index === 0 && $index === doneCount()) {
                    <label>Escenario
                      <select class="sel" [ngModel]="scenario()" (ngModelChange)="scenario.set($event)" name="scenario">
                        @for (c of scenarios; track c.key) { <option [value]="c.key">{{ c.label }}</option> }
                      </select>
                    </label>
                  }
                  @if ($index === doneCount()) {
                    <div class="row">
                      <button class="primary" [disabled]="busy() !== ''" (click)="runStep($index)">
                        @if (busy() === 'step') { <span class="spin"></span> } @else { <app-icon name="play" [size]="14" /> }
                        {{ s.cta }}
                      </button>
                    </div>
                  }
                  @if (results()[$index]; as r) {
                    <div class="res">
                      <div class="row">
                        @if (r.order; as o) {
                          <span class="pill t-{{ tone(o.status) }}">{{ statusLabel(o.status) }}</span>
                          <app-traffic [level]="o.traffic" [reason]="o.traffic_reason" />
                          @if (dnote(o); as n) { <span class="pill t-blue">Dropi: {{ n }}</span> }
                          <span class="sub mono">{{ o.shopify_name }}</span>
                        }
                      </div>
                      <span class="sub">{{ r.message }}</span>
                      @if (r.events.length) { <app-tool-trace [events]="r.events" /> }
                      @if (r.calls.length) { <ng-container [ngTemplateOutlet]="callList" [ngTemplateOutletContext]="{ $implicit: r.calls }" /> }
                    </div>
                  }
                </div>
              </li>
            }
          </ol>
          <div class="foot">
            <button (click)="resetScript()" [disabled]="busy() !== ''">Reiniciar guion</button>
            <button class="danger" (click)="resetData()" [disabled]="busy() !== ''">Reiniciar datos de demo</button>
          </div>
        </section>

        <section class="zone" aria-label="Cliente simulado">
          <div class="sec-head"><h2>2 · Cliente simulado</h2></div>
          <div class="card zone">
            <label>Cliente
              <select class="sel" [ngModel]="phone()" (ngModelChange)="pickPhone($event)" name="phone">
                @for (p of state()?.phones ?? []; track p.phone) {
                  <option [value]="p.phone">{{ p.name }} · {{ fmtPhone(p.phone) }} · {{ profileLabel(p.profile) }}</option>
                }
              </select>
            </label>
            <div class="msgs box" aria-label="Conversación">
              @for (m of thread()?.messages ?? []; track m.id) {
                <div class="bubble" [class.outbound]="m.direction === 'outbound'">{{ m.body }}<small class="sub">{{ ago(m.created_at) }} · {{ m.status }}</small></div>
              } @empty {
                <span class="sub">Sin mensajes todavía.</span>
              }
            </div>
            <div class="chips">
              @for (q of quick; track q) { <button class="chip" (click)="say(q)" [disabled]="busy() !== '' || !phone()">{{ q }}</button> }
            </div>
            <form class="compose" (ngSubmit)="say(draft())">
              <input name="draft" [ngModel]="draft()" (ngModelChange)="draft.set($event)" placeholder="Escribe como el cliente…" maxlength="500" />
              <button class="primary" [disabled]="busy() !== '' || !phone() || !draft().trim()">
                <app-icon name="send" [size]="14" />Enviar como cliente
              </button>
            </form>
          </div>
        </section>

        <section class="zone wide" aria-label="Dropi simulado">
          <div class="sec-head">
            <h2>3 · Dropi {{ state()?.dropi_mode === 'hybrid' ? 'híbrido' : 'simulado' }}</h2>
            <span class="sub xs">Se actualiza cada 4 s</span>
          </div>
          <div class="card tbl-wrap">
            <table class="tbl">
              <thead><tr><th>ID Dropi</th><th>Pedido</th><th>Cliente</th><th>Ciudad</th><th>Estado en Dropi</th><th>Guía</th><th>Cambiar estado</th></tr></thead>
              <tbody>
                @for (d of state()?.dropi ?? []; track d.dropi_id) {
                  <tr>
                    <td class="mono">{{ d.dropi_id }}</td>
                    <td class="mono sub">{{ d.shop_order_number }}</td>
                    <td>{{ properName(d.customer_name) }}<br><span class="sub">{{ money(d.total) }}</span></td>
                    <td>{{ d.city }}</td>
                    <td><span class="pill t-blue">{{ d.status }}</span>@if (d.novelty) {<br><span class="sub">{{ d.novelty }}</span>}</td>
                    <td class="mono sub">{{ d.tracking_code || '—' }}</td>
                    <td>
                      @if (linked(d.dropi_id); as oid) {
                        <select [ngModel]="''" (ngModelChange)="setDropi(oid, $event)" [name]="'st' + d.dropi_id" [disabled]="busy() !== ''" aria-label="Cambiar estado">
                          <option value="">Elegir estado…</option>
                          @for (s of state()?.statuses ?? []; track s) { <option [value]="s">{{ s }}</option> }
                        </select>
                      } @else { <span class="sub">Sin pedido en TuyOS</span> }
                    </td>
                  </tr>
                } @empty {
                  <tr><td colspan="7" class="sub">Aún no hay pedidos en Dropi. Avanza el guion hasta el paso 3.</td></tr>
                }
              </tbody>
            </table>
          </div>
          <div class="foot">
            <button [disabled]="busy() !== ''" (click)="run('dispatch')"><app-icon name="truck" [size]="15" />Enviar confirmados a Dropi</button>
            <button [disabled]="busy() !== ''" (click)="run('sync')"><app-icon name="refresh" [size]="15" />Sincronizar con Dropi ahora</button>
            <button [disabled]="busy() !== ''" (click)="run('sweep')"><app-icon name="search" [size]="15" />Correr barrido</button>
          </div>
          <span class="section-label">Llamadas al MCP de Dropi</span>
          <ng-container [ngTemplateOutlet]="callList" [ngTemplateOutletContext]="{ $implicit: (state()?.calls ?? []).slice().reverse() }" />
        </section>

        <section class="zone wide" aria-label="Funciones nuevas">
          <div class="sec-head"><h2>4 · Funciones nuevas</h2></div>
          <p class="sub">Cada botón prepara el mundo exterior (un rechazo de Dropi, un cliente que escribe, un aviso viejo) y corre el código real de TuyOS. No dependen del guion de 8 pasos.</p>
          <ul class="feats">
            @for (f of features; track f.key) {
              <li class="card feat" [attr.data-feature]="f.key">
                <h3>{{ f.title }}</h3>
                <span class="sub">{{ f.shows }}</span>
                <span class="look"><b>Dónde mirar:</b> {{ f.look }}</span>
                <div class="row">
                  <button class="primary" [disabled]="busy() !== ''" (click)="feature(f.key)">
                    @if (busy() === 'feat:' + f.key) { <span class="spin"></span> } @else { <app-icon name="play" [size]="14" /> }
                    {{ f.cta }}
                  </button>
                  @if (f.key === 'integracion_caida') {
                    <button [disabled]="busy() !== ''" (click)="feature('integracion_restablecida')"><app-icon name="refresh" [size]="14" />Restablecer</button>
                  }
                </div>
                @if (featureResults()[f.key]; as r) {
                  <div class="out">
                    <div class="row">
                      @if (r.order; as o) {
                        <span class="pill t-{{ tone(o.status) }}">{{ statusLabel(o.status) }}</span>
                        <span class="sub mono">{{ o.shopify_name }}</span>
                      }
                      <a class="btn sm" [routerLink]="f.link" [queryParams]="f.order && r.order ? { id: r.order.id } : null">Abrir</a>
                    </div>
                    <span class="sub">{{ r.message }}</span>
                  </div>
                }
              </li>
            }
          </ul>
          <span class="sub xs">El Tablero ya trae tareas de ejemplo en todas las columnas (por hacer, en curso, por aprobar y hecho).</span>
        </section>
      </div>
    </main>

    <ng-template #callList let-calls>
      @if (calls.length) {
        <ul class="card rows calls" aria-label="Llamadas al MCP de Dropi">
          @for (c of calls; track c.seq) {
            <li>
              <span><span class="mono">{{ c.tool }}</span> <span class="mono sub xs">{{ c.ms }} ms</span></span>
              <span class="row">
                <span class="dot" [class]="c.ok ? 't-green' : 't-red'"></span>
                <span class="pill sm" [class]="c.simulated ? 't-amber' : 't-blue'">{{ c.simulated ? 'Simulado' : 'Real' }}</span>
              </span>
              <span class="sum sub">{{ c.summary }}</span>
            </li>
          }
        </ul>
      } @else {
        <span class="sub">Sin llamadas todavía.</span>
      }
    </ng-template>
  `,
})
export class DemoPage implements OnInit, OnDestroy {
  private api = inject(Api);
  protected theme = inject(Theme);
  protected script = SCRIPT;
  protected scenarios = SCENARIOS;
  protected quick = QUICK;
  protected features = FEATURES;
  protected tone = tone;
  protected statusLabel = statusLabel;
  protected money = money;
  protected properName = properName;
  protected fmtPhone = fmtPhone;
  protected ago = ago;
  protected fullDate = fullDate;

  state = signal<DemoState | null>(null);
  thread = signal<Thread | null>(null);
  phone = signal('');
  draft = signal('');
  scenario = signal<DemoScenario>('normal');
  orderId = signal<number | null>(this.readNum(ORDER_KEY));
  doneCount = signal(this.readNum(STEP_KEY) ?? 0);
  results = signal<Record<number, DemoStep>>({});
  busy = signal<string>('');
  featureResults = signal<Partial<Record<DemoFeature, DemoStep>>>({});
  flash = signal<{ text: string; err: boolean } | null>(null);
  private timer?: ReturnType<typeof setInterval>;
  private flashTimer?: ReturnType<typeof setTimeout>;

  current = computed(() => {
    const id = this.orderId();
    return id == null ? null : this.state()?.orders.find((o) => o.id === id) ?? null;
  });

  /** Loads the state, then polls every 4 s while the tab is visible and no step is running. */
  ngOnInit() {
    this.refresh(true);
    this.timer = setInterval(() => { if (!document.hidden && this.busy() === '') this.refresh(false); }, 4000);
  }
  ngOnDestroy() {
    clearInterval(this.timer);
    clearTimeout(this.flashTimer);
  }

  protected dnote(o: { status: string; dropi_status?: string | null }) { return dropiNote(o); }
  protected profileLabel(p: string) { return p === 'riesgosa' ? 'riesgosa' : p === 'sin_huella' ? 'sin huella' : 'segura'; }
  protected linked(dropiId: string): number | null {
    return this.state()?.orders.find((o) => o.dropi_order_id === dropiId)?.id ?? null;
  }

  private refresh(first: boolean) {
    this.api.demoState().subscribe({
      next: (s) => {
        this.state.set(s);
        if (!this.phone() || !s.phones.some((p) => p.phone === this.phone())) {
          const cur = this.orderId() == null ? null : s.orders.find((o) => o.id === this.orderId());
          const pick = (cur?.phone && s.phones.find((p) => p.phone === cur.phone)?.phone) || s.phones[0]?.phone || '';
          this.phone.set(pick);
        }
        this.loadThread();
        if (first && this.orderId() != null && !s.orders.some((o) => o.id === this.orderId())) this.resetScript(false);
      },
      error: () => { /* the next tick retries */ },
    });
  }

  private loadThread() {
    const p = this.phone();
    if (!p) { this.thread.set(null); return; }
    this.api.thread(p).subscribe({
      next: (t) => { if (p === this.phone()) this.thread.set(t); },
      error: () => { if (p === this.phone()) this.thread.set(null); },
    });
  }

  pickPhone(p: string) { this.phone.set(p); this.thread.set(null); this.loadThread(); }

  /** Runs one request, shows its toast and refreshes the panels. */
  private exec(call: Observable<DemoStep>, kind: string, onOk?: (r: DemoStep) => void) {
    this.busy.set(kind);
    call.subscribe({
      next: (r) => {
        this.busy.set('');
        this.toast(r.message || 'Listo', !r.ok);
        onOk?.(r);
        this.refresh(false);
      },
      error: (e) => {
        this.busy.set('');
        const d = e.error?.detail;
        this.toast(typeof d === 'string' ? d : 'No se pudo completar la acción', true);
        this.refresh(false);
      },
    });
  }

  runStep(i: number) {
    const id = this.orderId();
    let call: Observable<DemoStep>;
    switch (i) {
      case 0: call = this.api.demoNewOrder(this.scenario(), 'candela'); break;
      case 1: call = this.api.demoInbound({ order_id: id, text: 'Sí, confirmo' }); break;
      case 2: call = this.api.demoRun('dispatch'); break;
      case 3: call = this.api.demoDropi(id!, 'GUIA GENERADA'); break;
      case 4: call = this.api.demoDropi(id!, 'EN TRANSITO'); break;
      case 5: call = this.api.demoDropi(id!, 'NOVEDAD', 'Dirección no encontrada'); break;
      case 6: call = this.api.demoInbound({ order_id: id, text: 'Sí, mañana estoy en casa toda la tarde' }); break;
      default: call = this.api.demoDropi(id!, 'ENTREGADO'); break;
    }
    if (i > 0 && id == null) { this.toast('Primero crea el pedido del paso 1', true); return; }
    this.exec(call, 'step', (r) => {
      if (i === 0 && r.order) { this.orderId.set(r.order.id); this.save(ORDER_KEY, r.order.id); }
      this.results.update((m) => ({ ...m, [i]: r }));
      this.doneCount.set(i + 1);
      this.save(STEP_KEY, i + 1);
    });
  }

  /** Runs one "Funciones nuevas" scenario and keeps its result under its card. */
  feature(key: DemoFeature) {
    const card = key === 'integracion_restablecida' ? 'integracion_caida' : key;
    this.exec(this.api.demoScenario(key), 'feat:' + key, (r) => {
      this.featureResults.update((m) => ({ ...m, [card]: r }));
      this.api.loadAlerts(); // the red banner of the "integración caída" scenario
    });
  }

  say(text: string) {
    const t = text.trim();
    if (!t || !this.phone()) return;
    this.exec(this.api.demoInbound({ phone: this.phone(), text: t }), 'act', () => this.draft.set(''));
  }

  run(job: 'dispatch' | 'sync' | 'sweep') { this.exec(this.api.demoRun(job), 'act'); }

  setDropi(orderId: number, status: string) {
    if (!status) return;
    this.exec(this.api.demoDropi(orderId, status), 'act');
  }

  resetScript(notify = true) {
    this.orderId.set(null);
    this.doneCount.set(0);
    this.results.set({});
    try { localStorage.removeItem(ORDER_KEY); localStorage.removeItem(STEP_KEY); } catch { /* private mode */ }
    if (notify) this.toast('Guion reiniciado', false);
  }

  resetData() {
    if (!window.confirm('¿Reiniciar los datos de demo? Se borran los pedidos de ejemplo y se vuelven a sembrar.')) return;
    this.busy.set('act');
    this.api.demoReset().subscribe({
      next: (r) => {
        this.busy.set('');
        this.resetScript(false);
        this.toast(`Datos de demo reiniciados (${r.orders} pedidos)`, false);
        this.refresh(false);
      },
      error: (e) => {
        this.busy.set('');
        this.toast(e.error?.detail ?? 'No se pudo reiniciar', true);
      },
    });
  }

  private toast(text: string, err: boolean) {
    this.flash.set({ text, err });
    clearTimeout(this.flashTimer);
    this.flashTimer = setTimeout(() => this.flash.set(null), 5000);
  }
  private readNum(k: string): number | null {
    try { const v = localStorage.getItem(k); return v == null ? null : Number(v); } catch { return null; }
  }
  private save(k: string, v: number) {
    try { localStorage.setItem(k, String(v)); } catch { /* private mode */ }
  }
}
