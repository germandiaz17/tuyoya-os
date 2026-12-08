/**
 * Integrations page: status of Dropi, WhatsApp, Shopify and Claude from /api/integrations.
 * Dropi connects through OAuth: connect() redirects to the authorization URL, the backend
 * callback returns here with ?dropi=ok|error, and test() lists the MCP tools to prove the
 * session works. In demo mode the simulated integrations are labelled as such.
 */

import { Component, OnInit, computed, inject, signal } from '@angular/core';
import { ActivatedRoute, Router } from '@angular/router';
import { Api, Integration, IntegrationHealth, McpTestResult } from '../api';
import { Icon } from '../icon';
import { Theme } from '../theme';
import { fullDate } from '../ui';

const HINT: Record<string, string> = {
  whatsapp: 'Se configura en el archivo .env del servidor (token y número de WhatsApp Business).',
  shopify: 'Se configura en el archivo .env del servidor (tienda y secreto del webhook).',
  claude: 'Se configura en el archivo .env del servidor (ANTHROPIC_API_KEY). Activa al asistente que responde a los clientes.',
};
/** Backend integration key -> health key (the chat assistant is `claude` in the list, `anthropic` in health). */
const HEALTH_KEY: Record<string, string> = { claude: 'anthropic' };
const DOT: Record<string, string> = { ok: 't-green', warn: 't-amber', down: 't-red' };
const ROLE: Record<string, string> = {
  whatsapp: 'Mensajes y avisos a tus clientes',
  shopify: 'Pedidos nuevos de la tienda',
  claude: 'Asistente que responde en el chat',
};

@Component({
  selector: 'app-integrations',
  imports: [Icon],
  styles: [`
    :host { display: block; }
    .lead { max-width: 640px; color: var(--muted); font-size: 13.5px; }
    .dropi { display: flex; flex-direction: column; gap: 14px; padding: 16px 18px; }
    .dropi.t-green { box-shadow: inset 3px 0 0 var(--green); }
    .dropi.t-gray { box-shadow: inset 3px 0 0 var(--line-strong); }
    .hd { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
    .hd h2 { font-size: 15px; }
    .hd .state { display: inline-flex; align-items: center; gap: 6px; font-weight: 500; }
    .hdetail { display: flex; align-items: center; gap: 6px; font-size: 12.5px; }
    .hdetail.t-red { color: var(--red); }
    .hdetail.t-amber { color: var(--amber); }
    .badge { font: 600 10.5px 'Geist Mono', monospace; letter-spacing: .05em; padding: 1px 6px; border-radius: 4px; background: var(--blue-bg); color: var(--blue); }
    .kv b { overflow-wrap: anywhere; }
    .acts { display: flex; flex-wrap: wrap; gap: 8px; }
    .tools { margin: 0; padding: 0; list-style: none; }
    .tools li { display: flex; flex-direction: column; gap: 1px; padding: 8px 12px; }
    .tools .mono { font-size: 12.5px; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 12px; }
    .mini { display: flex; flex-direction: column; gap: 6px; }
    .mini .hd h2 { font-size: 13px; }
    .mini .hint { font-size: 12px; color: var(--muted); }
    .sec { display: flex; flex-direction: column; gap: 8px; }
    .skels { display: flex; flex-direction: column; gap: 10px; }
    @media (max-width: 639px) { .acts button { flex: 1 1 100%; min-height: 40px; } }
  `],
  template: `
    <main class="page">
      <header class="top bar">
        <div>
          <h1>Integraciones</h1>
          <small>Conexiones de TuyOS</small>
        </div>
        <div class="top-actions">
          <button class="icon-btn only-mobile" [attr.aria-label]="theme.current() === 'dark' ? 'Tema claro' : 'Tema oscuro'" (click)="theme.toggle()">
            <app-icon [name]="theme.current() === 'dark' ? 'sun' : 'moon'" [size]="17" />
          </button>
        </div>
      </header>

      <p class="lead">TuyOS trabaja sobre el MCP oficial de Dropi: así crea, consulta y sigue tus pedidos sin que entres a Dropi.</p>

      @if (flash(); as f) { <p class="toast" [class.err]="f.err" role="status">{{ f.text }}</p> }

      @if (!loaded()) {
        <div class="skels" aria-busy="true" aria-label="Cargando integraciones">
          <span class="skel" style="height:190px"></span>
          <div class="grid"><span class="skel" style="height:96px"></span><span class="skel" style="height:96px"></span><span class="skel" style="height:96px"></span></div>
        </div>
      } @else if (loadError()) {
        <div class="card empty-state"><b>No se pudieron cargar las integraciones</b><button class="sm" (click)="load()">Reintentar</button></div>
      } @else {
        @if (dropi(); as d) {
          <section class="card dropi" [class]="d.connected ? 't-green' : 't-gray'" aria-label="Dropi">
            <div class="hd">
              <span class="dot" [class]="dot(d)"></span>
              <h2>{{ d.name }}</h2>
              <span class="badge">MCP</span>
              <span class="state sub">{{ d.connected ? 'Conectado' : 'Sin conectar' }}</span>
              @if (d.simulated) { <span class="pill t-amber">Simulado</span> }
            </div>
            @if (d.simulated && d.detail) { <span class="sub">{{ d.detail }}</span> }
            @if (health(d); as h) { <span class="hdetail" [class]="DOT[h.status]">{{ h.detail }}</span> }
            <div class="kv">
              <div class="wide"><span>Servidor</span><b class="mono">{{ d.url || 'https://mcp.dropi.co/mcp' }}</b></div>
              <div><span>Acceso</span><b>{{ d.mode === 'oauth' ? 'Inicio de sesión' : d.mode === 'token' ? 'Token' : d.mode === 'demo' ? 'Demo (simulado)' : '—' }}</b></div>
              <div><span>Vence</span><b>{{ d.expires_at ? fullDate(d.expires_at) : '—' }}</b></div>
              @if (d.connected && d.tools?.length) {
                <div class="wide"><span>Herramientas</span><b class="mono">{{ d.tools!.length }}</b></div>
              }
            </div>
            @if (d.last_error) { <p class="note bad">{{ d.last_error }}</p> }
            <div class="acts">
              <button class="primary" [disabled]="busy() === 'connect'" (click)="connect()">
                <app-icon name="plug" [size]="16" />{{ busy() === 'connect' ? 'Abriendo…' : d.connected ? 'Reconectar' : 'Conectar' }}
              </button>
              <button [disabled]="!d.connected || busy() === 'test'" (click)="test()">
                <app-icon name="refresh" [size]="16" />{{ busy() === 'test' ? 'Probando…' : 'Probar conexión' }}
              </button>
              @if (d.connected && d.mode !== 'demo') { <button class="danger" [disabled]="busy() === 'disconnect'" (click)="disconnect()">Desconectar</button> }
            </div>

            @if (d.mode === 'demo') {
              <p class="note">Conecta tu cuenta real de Dropi para leer flete y ciudades reales; los pedidos de demo siguen simulados.</p>
            }
            @if (result(); as r) {
              <div class="sec">
                @if (r.ok) {
                  <span class="section-label">{{ r.tools.length }} herramientas disponibles</span>
                  <ul class="card rows tools">
                    @for (t of r.tools; track t.name) {
                      <li><span class="mono">{{ t.name }}</span><span class="sub">{{ t.description }}</span></li>
                    }
                  </ul>
                } @else {
                  <p class="note bad">{{ r.error || 'La conexión con Dropi falló.' }}</p>
                }
              </div>
            }
          </section>
        }

        <div class="grid">
          @for (i of others(); track i.key) {
            <section class="card mini" [attr.aria-label]="i.name">
              <div class="hd">
                <span class="dot" [class]="dot(i)"></span>
                <h2>{{ i.name }}</h2>
                @if (i.simulated) { <span class="pill t-amber" style="margin-left:auto">Simulado</span> }
                <span class="state sub xs" [style.margin-left]="i.simulated ? '0' : 'auto'">{{ i.connected ? 'Conectado' : 'Sin conectar' }}</span>
              </div>
              @if (health(i); as h) { <span class="hdetail" [class]="DOT[h.status]">{{ h.detail }}</span> }
              <span class="sub">{{ i.detail || role[i.key] }}</span>
              @if (i.last_error) { <p class="note bad">{{ i.last_error }}</p> }
              <p class="hint">{{ hint[i.key] || 'Se configura en el archivo .env del servidor.' }}</p>
            </section>
          }
          @for (h of extraHealth(); track h.key) {
            <section class="card mini" [attr.aria-label]="h.name">
              <div class="hd">
                <span class="dot" [class]="DOT[h.status]"></span>
                <h2>{{ h.name }}</h2>
              </div>
              <span class="hdetail" [class]="DOT[h.status]">{{ h.detail }}</span>
              <p class="hint">Se guarda en la carpeta backups del servidor.</p>
            </section>
          }
        </div>
      }
    </main>
  `,
})
export class Integrations implements OnInit {
  private api = inject(Api);
  private route = inject(ActivatedRoute);
  private router = inject(Router);
  protected theme = inject(Theme);
  protected fullDate = fullDate;
  protected hint = HINT;
  protected role = ROLE;
  protected DOT = DOT;

  items = signal<Integration[]>([]);
  healthItems = signal<IntegrationHealth[]>([]);
  loaded = signal(false);
  loadError = signal(false);
  busy = signal<'' | 'connect' | 'test' | 'disconnect'>('');
  result = signal<McpTestResult | null>(null);
  flash = signal<{ text: string; err: boolean } | null>(null);
  dropi = computed(() => this.items().find((i) => i.key === 'dropi') ?? null);
  others = computed(() => this.items().filter((i) => i.key !== 'dropi'));
  /** Health entries that are not an integration (e.g. the daily backup): shown as their own card. */
  extraHealth = computed(() => {
    const known = new Set(this.items().map((i) => HEALTH_KEY[i.key] ?? i.key));
    return this.healthItems().filter((h) => !known.has(h.key));
  });

  ngOnInit() {
    const q = this.route.snapshot.queryParamMap;
    const status = q.get('dropi');
    if (status === 'ok') this.flash.set({ text: 'Dropi conectado', err: false });
    else if (status === 'error') this.flash.set({ text: 'No se pudo conectar Dropi' + (q.get('reason') ? ': ' + q.get('reason') : ''), err: true });
    if (status) this.router.navigate([], { queryParams: { dropi: null, reason: null }, queryParamsHandling: 'merge', replaceUrl: true });
    this.load();
  }

  /** Health of an integration (green / yellow / red), if the backend reported it. */
  protected health(i: Integration): IntegrationHealth | null {
    const key = HEALTH_KEY[i.key] ?? i.key;
    return this.healthItems().find((h) => h.key === key) ?? null;
  }

  /** Dot colour: health when known, else connected / not connected. */
  protected dot(i: Integration): string {
    const h = this.health(i);
    return h ? DOT[h.status] : i.connected ? 't-green' : 't-gray';
  }

  load() {
    this.loadError.set(false);
    this.api.integrationsHealth().subscribe({ next: (h) => this.healthItems.set(h), error: () => this.healthItems.set([]) });
    this.api.integrations().subscribe({
      next: (i) => { this.items.set(i); this.loaded.set(true); },
      error: () => { this.loaded.set(true); this.loadError.set(true); },
    });
  }

  /** Starts the Dropi OAuth login: the backend returns the authorization URL and the browser leaves. */
  connect() {
    this.busy.set('connect');
    this.api.connectDropi().subscribe({
      next: (r) => { window.location.href = r.authorize_url; },
      error: (e) => { this.busy.set(''); this.flash.set({ text: e.error?.detail ?? 'No se pudo iniciar la conexión', err: true }); },
    });
  }

  /** Lists the Dropi MCP tools to prove the session works. */
  test() {
    this.busy.set('test');
    this.flash.set(null);
    this.api.testDropi().subscribe({
      next: (r) => { this.busy.set(''); this.result.set(r); },
      error: (e) => { this.busy.set(''); this.result.set({ ok: false, tools: [], error: e.error?.detail ?? 'No se pudo probar la conexión' }); },
    });
  }

  disconnect() {
    if (!window.confirm('¿Desconectar Dropi? TuyOS dejará de consultar y crear pedidos por el MCP.')) return;
    this.busy.set('disconnect');
    this.api.disconnectDropi().subscribe({
      next: () => { this.busy.set(''); this.result.set(null); this.flash.set({ text: 'Dropi desconectado', err: false }); this.load(); },
      error: (e) => { this.busy.set(''); this.flash.set({ text: e.error?.detail ?? 'No se pudo desconectar', err: true }); },
    });
  }
}
