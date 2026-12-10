/**
 * Stock page ("termómetro"): per product, how many days of operation are left with the supplier's
 * stock in Dropi, a level chip, a thermometer bar and a 7-day sparkline. Data from GET /api/stock;
 * "Actualizar" queues POST /api/stock/refresh and reloads ~20 s later (the job is asynchronous).
 * Levels and actions come from the backend; the bar only draws them (fill = days / 2x watch days).
 */

import { Component, OnDestroy, OnInit, computed, inject, signal } from '@angular/core';
import { Api, StockProduct, StockReport } from '../api';
import { Icon } from '../icon';
import { Theme } from '../theme';
import { ago, daysText, fullDate, runsOutText, stockTone } from '../ui';

const num = (v: number | null | undefined, digits = 0) =>
  v == null ? '—' : v.toLocaleString('es-CO', { maximumFractionDigits: digits });

@Component({
  selector: 'app-stock',
  imports: [Icon],
  styles: [`
    :host { display: block; }
    .list { display: flex; flex-direction: column; gap: 12px; }
    @media (min-width: 900px) { .list { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); align-items: start; } }
    .pcard { display: flex; flex-direction: column; gap: 10px; box-shadow: inset 3px 0 0 var(--tc, var(--line-strong)); }
    .hd { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
    .hd h2 { font-size: 14px; overflow-wrap: anywhere; }
    .big { display: flex; align-items: baseline; gap: 8px; }
    .big b { font: 500 26px 'Geist Mono', ui-monospace, monospace; letter-spacing: -0.02em; color: var(--tc, var(--ink)); }
    .big.none b { font-size: 18px; color: var(--muted); }
    .big .when { color: var(--muted); font-size: 13px; }
    .therm { position: relative; height: 12px; border-radius: 6px; background: var(--raised); border: 1px solid var(--line); overflow: hidden; }
    .therm .fill { position: absolute; inset: 0 auto 0 0; background: var(--tc, var(--gray)); border-radius: 6px 0 0 6px; transition: width .3s; }
    .therm .tick { position: absolute; top: 0; bottom: 0; width: 1px; background: var(--ink); opacity: .45; }
    .ticks { position: relative; height: 14px; font-size: 10.5px; color: var(--muted); }
    .ticks span { position: absolute; transform: translateX(-50%); white-space: nowrap; }
    .facts { display: flex; flex-direction: column; gap: 2px; }
    .action { font-weight: 600; color: var(--ink); }
    .foot { display: flex; align-items: flex-end; justify-content: space-between; gap: 12px; }
    .spark { flex: 0 0 auto; color: var(--tc, var(--gray)); }
    .vars { margin-top: 2px; border-top: 1px solid var(--line); padding-top: 8px; display: flex; flex-direction: column; gap: 6px; }
    .var { display: flex; align-items: center; gap: 8px; font-size: 12.5px; }
    .var .lbl { flex: 1; min-width: 0; overflow-wrap: anywhere; }
    .var .d { font-family: 'Geist Mono', ui-monospace, monospace; color: var(--muted); }
    .skels { display: flex; flex-direction: column; gap: 12px; }
  `],
  template: `
    <main class="page">
      <header class="top bar">
        <div>
          <h1>Stock</h1>
          <small>Días de operación con el stock del proveedor en Dropi</small>
        </div>
        <div class="top-actions">
          @if (report(); as r) {
            <small [title]="fullDate(r.taken_at)">{{ r.taken_at ? 'Última lectura: ' + ago(r.taken_at) : 'Sin lecturas todavía' }}</small>
          }
          <button class="sm" (click)="refresh()" [disabled]="refreshing()">
            <app-icon name="refresh" [size]="15" />{{ refreshing() ? 'Actualizando…' : 'Actualizar' }}
          </button>
          <button class="icon-btn only-mobile" [attr.aria-label]="theme.current() === 'dark' ? 'Tema claro' : 'Tema oscuro'" (click)="theme.toggle()">
            <app-icon [name]="theme.current() === 'dark' ? 'sun' : 'moon'" [size]="17" />
          </button>
        </div>
      </header>

      @if (error()) { <p class="toast err" role="alert">No se pudo leer el stock. Intenta de nuevo en un momento.</p> }

      @if (!report()) {
        @if (!error()) {
          <div class="skels" aria-busy="true" aria-label="Cargando stock">
            <span class="skel" style="height:170px"></span><span class="skel" style="height:170px"></span>
          </div>
        }
      } @else if (!report()!.products.length) {
        <div class="card empty-state">
          <b>Aún no hay lecturas de stock</b>
          <span>La primera lectura llega en máximo 3 horas, o ahora mismo con «Actualizar».</span>
        </div>
      } @else {
        @if (!report()!.taken_at) {
          <p class="sub">Aún no hay una lectura de stock: llega en máximo 3 horas, o ahora mismo con «Actualizar».</p>
        }
        <section class="list" aria-label="Productos">
          @for (p of report()!.products; track p.key) {
            <article class="card pcard t-{{ tone(p.level) }}">
              <div class="hd">
                <h2>{{ p.name }}</h2>
                <span class="pill t-{{ tone(p.level) }}">{{ p.level_label }}</span>
              </div>
              <div class="big" [class.none]="p.days_left == null && p.level !== 'out'">
                <b>{{ p.level === 'out' ? '0 días' : daysText(p.days_left) }}</b>
                @if (runsOutText(p.runs_out_on, p.level === 'out'); as when) { <small class="when">{{ when }}</small> }
              </div>
              <div>
                <div class="therm" role="img" [attr.aria-label]="'Termómetro de stock: ' + daysText(p.days_left)">
                  <i class="fill" [style.width.%]="fill(p)"></i>
                  @for (t of ticks(); track t.days) { <i class="tick" [style.left.%]="t.pct"></i> }
                </div>
                <div class="ticks" aria-hidden="true">
                  @for (t of ticks(); track t.days) { <span [style.left.%]="t.pct">{{ t.days }} d</span> }
                </div>
              </div>
              <div class="foot">
                <div class="facts">
                  <span class="sub">
                    {{ num(p.stock) }} u. en Dropi · se van {{ num(p.per_day, 1) }}/día · tú vendes {{ num(p.own_per_day, 1) }}/día
                  </span>
                  @if (p.pending_units > 0) { <span class="sub">{{ p.pending_units }} u. en pedidos por despachar</span> }
                  @if (p.last_restock_at) { <span class="sub" [title]="fullDate(p.last_restock_at)">Última reposición: {{ ago(p.last_restock_at) }}</span> }
                  <span class="action">{{ p.action }}</span>
                </div>
                @if (spark(p); as s) {
                  <svg class="spark" width="96" height="32" viewBox="0 0 96 32" role="img" aria-label="Stock de los últimos 7 días">
                    <polyline [attr.points]="s" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" />
                  </svg>
                }
              </div>
              @if (p.variations?.length) {
                <div class="vars">
                  <h3>Variaciones</h3>
                  @for (v of p.variations; track v.id) {
                    <div class="var">
                      <span class="lbl">{{ v.label || ('#' + v.id) }}</span>
                      <span class="sub">{{ num(v.stock) }} u.</span>
                      <span class="d" [attr.title]="runsOutText(v.runs_out_on, v.level === 'out')">{{ daysText(v.days_left) }}</span>
                      <span class="pill t-{{ tone(v.level) }}">{{ levelText(v.level) }}</span>
                    </div>
                  }
                </div>
              }
            </article>
          }
        </section>
      }
    </main>
  `,
})
export class StockPage implements OnInit, OnDestroy {
  private api = inject(Api);
  protected theme = inject(Theme);
  protected tone = stockTone;
  protected daysText = daysText;
  protected runsOutText = runsOutText;
  protected ago = ago;
  protected fullDate = fullDate;
  protected num = num;

  report = signal<StockReport | null>(null);
  error = signal(false);
  refreshing = signal(false);

  /** Scale of the bar in days: twice the "watch" threshold. */
  private scale = computed(() => (this.report()?.thresholds.watch_days ?? 14) * 2);
  ticks = computed(() => {
    const t = this.report()?.thresholds;
    const max = this.scale();
    return t ? [t.critical_days, t.risk_days, t.watch_days].map((days) => ({ days, pct: Math.min(100, (days / max) * 100) })) : [];
  });

  private timers: ReturnType<typeof setTimeout>[] = [];

  ngOnInit() { this.load(); }
  ngOnDestroy() { this.timers.forEach(clearTimeout); }

  protected fill(p: StockProduct): number {
    if (p.level === 'out' || p.days_left == null) return 0;
    return Math.max(2, Math.min(p.days_left / this.scale(), 1) * 100);
  }

  protected levelText(level: string): string {
    return { ok: 'Sano', watch: 'Atento', risk: 'Riesgo', critical: 'Crítico', out: 'Agotado' }[level] ?? 'Sin datos';
  }

  /** Polyline points for a 96x32 sparkline; null with fewer than 2 points. */
  protected spark(p: StockProduct): string | null {
    const h = p.history ?? [];
    if (h.length < 2) return null;
    const vals = h.map((x) => x.stock);
    const min = Math.min(...vals), span = Math.max(...vals) - min || 1;
    return vals.map((v, i) => `${(2 + (i / (vals.length - 1)) * 92).toFixed(1)},${(29 - ((v - min) / span) * 26).toFixed(1)}`).join(' ');
  }

  refresh() {
    this.refreshing.set(true);
    this.api.refreshStock().subscribe({
      next: () => this.timers.push(setTimeout(() => { this.load(); this.refreshing.set(false); }, 20000)),
      error: () => this.refreshing.set(false),
    });
  }

  private load() {
    this.api.stock().subscribe({
      next: (r) => { this.report.set(r); this.error.set(false); },
      error: () => this.error.set(true),
    });
  }
}
