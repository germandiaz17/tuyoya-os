/**
 * Transportadoras page: which carrier delivers best for this store. Data from GET /api/carriers
 * (ranking with score 0-100, metrics per carrier, table by department) and a simulator backed by
 * GET /api/carriers/suggest. "Actualizar" queues POST /api/carriers/sync and reloads ~20 s later.
 * All numbers come from the backend; null is shown as "—".
 */

import { Component, OnDestroy, OnInit, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { HttpErrorResponse } from '@angular/common/http';
import { Api, CarrierConfidence, CarrierReport, CarrierSuggestion } from '../api';
import { Icon } from '../icon';
import { Theme } from '../theme';
import { ago, fullDate, money } from '../ui';

const POLICY: Record<string, string> = {
  entrega: 'Elegimos la transportadora con más probabilidad de entrega; si hay empate, la que deja más ganancia.',
  ganancia: 'Elegimos la transportadora que deja la mayor ganancia esperada, descontando el riesgo de devolución.',
  barata: 'Elegimos la transportadora más barata, sin mirar su historial de entregas.',
};

@Component({
  selector: 'app-carriers',
  imports: [Icon, FormsModule],
  styles: [`
    :host { display: block; }
    .cards { display: flex; flex-direction: column; gap: 12px; }
    @media (min-width: 900px) { .cards { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); align-items: start; } }
    .rcard { display: flex; flex-direction: column; gap: 10px; box-shadow: inset 3px 0 0 var(--tc, var(--line-strong)); }
    .hd { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
    .hd h2 { font-size: 15px; display: flex; align-items: baseline; gap: 8px; }
    .rank { font: 500 12px 'Geist Mono', ui-monospace, monospace; color: var(--muted); }
    .score { display: flex; align-items: center; gap: 10px; }
    .score b { font: 500 26px 'Geist Mono', ui-monospace, monospace; letter-spacing: -0.02em; color: var(--tc, var(--ink)); min-width: 44px; }
    .sbar { flex: 1; height: 10px; border-radius: 5px; background: var(--raised); border: 1px solid var(--line); overflow: hidden; }
    .sbar i { display: block; height: 100%; background: var(--tc, var(--gray)); border-radius: 5px 0 0 5px; transition: width .3s; }
    .verdict { font-weight: 600; }
    .mets { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px 12px; margin: 0; }
    @media (min-width: 520px) { .mets { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
    .mets div { display: flex; flex-direction: column; min-width: 0; }
    .mets dt { font-size: 11.5px; color: var(--muted); }
    .mets dd { margin: 0; font: 500 14px 'Geist Mono', ui-monospace, monospace; overflow-wrap: anywhere; }
    .tbl { min-width: 560px; }
    .tbl tbody tr { cursor: default; }
    .tbl .best { background: var(--green-bg); font-weight: 600; }
    .tbl .best-mark { color: var(--green); font-weight: 600; }
    .sim { display: flex; flex-direction: column; gap: 12px; }
    .sim form { display: grid; grid-template-columns: 1fr; gap: 10px; }
    @media (min-width: 720px) { .sim form { grid-template-columns: repeat(3, minmax(0, 1fr)) auto; align-items: end; } }
    .tbl tr.pick td { background: var(--green-bg); font-weight: 600; }
    .notes { margin: 0; padding-left: 18px; color: var(--muted); font-size: 12.5px; }
    .skels { display: flex; flex-direction: column; gap: 12px; }
    .err-card { display: flex; flex-direction: column; gap: 8px; align-items: flex-start; }
  `],
  template: `
    <main class="page">
      <header class="top bar">
        <div>
          <h1>Transportadoras</h1>
          <small>Cuál entrega mejor en tu tienda</small>
        </div>
        <div class="top-actions">
          @if (report(); as r) {
            <small [title]="fullDate(r.synced_at)">{{ r.synced_at ? 'Actualizado ' + ago(r.synced_at) : 'Sin sincronizar todavía' }}</small>
          }
          <button class="sm" (click)="refresh()" [disabled]="refreshing()">
            <app-icon name="refresh" [size]="15" />{{ refreshing() ? 'Actualizando…' : 'Actualizar' }}
          </button>
          <button class="icon-btn only-mobile" [attr.aria-label]="theme.current() === 'dark' ? 'Tema claro' : 'Tema oscuro'" (click)="theme.toggle()">
            <app-icon [name]="theme.current() === 'dark' ? 'sun' : 'moon'" [size]="17" />
          </button>
        </div>
      </header>

      @if (error()) {
        <div class="card err-card" role="alert">
          <b class="err">No se pudo leer las transportadoras.</b>
          <button class="sm" (click)="load()"><app-icon name="refresh" [size]="15" />Reintentar</button>
        </div>
      }

      @if (!report()) {
        @if (!error()) {
          <div class="skels" aria-busy="true" aria-label="Cargando transportadoras">
            <span class="skel" style="height:150px"></span><span class="skel" style="height:150px"></span>
          </div>
        }
      } @else {
        @let r = report()!;
        <p class="sub">{{ policyText(r.policy) }} Últimos {{ r.days }} días.</p>

        @if (!r.ranking.length) {
          <div class="card empty-state">
            <b>Aún no hay historial de transportadoras</b>
            <span>Pulsa «Actualizar» para traer los envíos de Dropi.</span>
          </div>
        } @else {
          <section class="cards" aria-label="Ranking de transportadoras">
            @for (c of r.ranking; track c.carrier; let i = $index) {
              <article class="card rcard t-{{ scoreTone(c.score) }}">
                <div class="hd">
                  <h2><span class="rank">#{{ i + 1 }}</span>{{ c.carrier }}</h2>
                  <span class="pill t-{{ confTone(c.confidence) }}" [title]="'Muestra: ' + c.sample + ' envíos cerrados'">Confianza {{ c.confidence }}</span>
                </div>
                <div class="score">
                  <b>{{ num(c.score) }}</b>
                  <div class="sbar" role="img" [attr.aria-label]="'Puntaje ' + num(c.score) + ' de 100'"><i [style.width.%]="clamp(c.score)"></i></div>
                </div>
                @if (c.verdict) { <span class="verdict">{{ c.verdict }}</span> }
                <dl class="mets">
                  <div><dt>Entregas</dt><dd>{{ c.delivered }} de {{ c.shipped }}</dd></div>
                  <div><dt>Devoluciones</dt><dd>{{ c.returned }} · {{ pct(c.return_rate) }}</dd></div>
                  <div><dt>Efectividad</dt><dd>{{ pct(c.effectiveness) }}</dd></div>
                  <div><dt>Novedades</dt><dd>{{ pct(c.novelty_rate) }}</dd></div>
                  <div><dt>Recuperación novedades</dt><dd>{{ pct(c.novelty_recovery) }}</dd></div>
                  <div><dt>Oficina</dt><dd>{{ pct(c.office_rate) }}</dd></div>
                  <div><dt>Días a entregar</dt><dd>{{ num(c.avg_days_to_deliver, 1) }}</dd></div>
                  <div><dt>Flete promedio</dt><dd>{{ cop(c.avg_freight) }}</dd></div>
                  <div><dt>Costo por entrega</dt><dd>{{ cop(c.cost_per_delivery) }}</dd></div>
                </dl>
              </article>
            }
          </section>
        }

        @if (r.by_department.length) {
          <section aria-label="Por departamento">
            <h2 class="section-label" style="margin-bottom:8px">Por departamento</h2>
            <div class="card tbl-wrap">
              <table class="tbl">
                <thead><tr><th>Departamento</th><th>Mejor</th><th>Transportadoras (prob. de entrega · muestra)</th></tr></thead>
                <tbody>
                  @for (d of r.by_department; track d.department) {
                    <tr>
                      <td>{{ d.department }}</td>
                      <td class="best-mark">{{ d.best || '—' }}</td>
                      <td>
                        @for (e of d.carriers; track e.carrier; let last = $last) {
                          <span [class.best]="e.carrier === d.best" [title]="'Confianza ' + e.confidence + ' · ' + e.delivered + ' entregados, ' + e.returned + ' devueltos'">
                            {{ e.carrier }} {{ pct(e.p) }} (n={{ e.sample }})</span>@if (!last) { · }
                        }
                      </td>
                    </tr>
                  }
                </tbody>
              </table>
            </div>
          </section>
        }

        @if (r.notes.length) {
          <ul class="notes">@for (n of r.notes; track $index) { <li>{{ n }}</li> }</ul>
        }

        <section class="card sim" aria-label="Simulador">
          <h2 class="section-label">Simulador</h2>
          <form (submit)="$event.preventDefault(); simulate()">
            <label>Ciudad<input name="city" [(ngModel)]="city" placeholder="Ibagué" autocomplete="off" /></label>
            <label>Departamento<input name="dep" [(ngModel)]="department" placeholder="Tolima" autocomplete="off" /></label>
            <label>Total del pedido<input name="total" type="number" inputmode="numeric" min="0" [(ngModel)]="total" placeholder="89900" /></label>
            <button class="sm" type="submit" [disabled]="simBusy()">{{ simBusy() ? 'Calculando…' : 'Simular' }}</button>
          </form>
          @if (simError()) { <p class="toast err" role="alert">{{ simError() }}</p> }
          @if (sim(); as s) {
            <p class="note">{{ s.reason }}</p>
            <div class="tbl-wrap">
              <table class="tbl">
                <thead><tr><th>Transportadora</th><th class="num">Costo</th><th class="num">Prob. entrega</th><th>Nivel</th><th class="num">Valor esperado</th><th>Elegida</th></tr></thead>
                <tbody>
                  @for (q of s.quotes; track q.carrier) {
                    <tr [class.pick]="q.chosen" [title]="q.reason">
                      <td>{{ q.carrier }}</td>
                      <td class="num">{{ q.cost == null ? '—' : money(q.cost) }}</td>
                      <td class="num">{{ pct(q.p) }}</td>
                      <td>{{ q.level }}@if (q.sample != null) { <small class="sub"> (n={{ q.sample }})</small> }</td>
                      <td class="num">{{ q.expected_value == null ? '—' : money(q.expected_value) }}</td>
                      <td>{{ q.chosen ? '✓ Elegida' : '' }}</td>
                    </tr>
                  } @empty { <tr><td colspan="6">Sin cotizaciones para ese destino.</td></tr> }
                </tbody>
              </table>
            </div>
          }
        </section>
      }
    </main>
  `,
})
export class CarriersPage implements OnInit, OnDestroy {
  private api = inject(Api);
  protected theme = inject(Theme);
  protected ago = ago;
  protected fullDate = fullDate;
  protected money = money;

  report = signal<CarrierReport | null>(null);
  error = signal(false);
  refreshing = signal(false);

  city = '';
  department = '';
  total: number | null = null;
  sim = signal<CarrierSuggestion | null>(null);
  simBusy = signal(false);
  simError = signal('');

  private timers: ReturnType<typeof setTimeout>[] = [];

  ngOnInit() { this.load(); }
  ngOnDestroy() { this.timers.forEach(clearTimeout); }

  protected policyText(p: string) { return POLICY[p] ?? POLICY['entrega']; }
  protected num(v: number | null | undefined, digits = 0) { return v == null ? '—' : v.toLocaleString('es-CO', { maximumFractionDigits: digits }); }
  protected pct(v: number | null | undefined) { return v == null ? '—' : `${this.num(v, 1)} %`; }
  protected cop(v: number | null | undefined) { return v == null ? '—' : money(v); }
  protected clamp(v: number | null | undefined) { return Math.max(0, Math.min(100, v ?? 0)); }
  protected scoreTone(s: number | null | undefined) { return s == null ? 'gray' : s >= 75 ? 'green' : s >= 55 ? 'amber' : 'red'; }
  protected confTone(c: CarrierConfidence) { return c === 'alta' ? 'green' : c === 'media' ? 'amber' : 'gray'; }

  load() {
    this.api.carriers().subscribe({
      next: (r) => { this.report.set(r); this.error.set(false); },
      error: () => this.error.set(true),
    });
  }

  refresh() {
    this.refreshing.set(true);
    this.api.syncCarriers().subscribe({
      next: () => this.timers.push(setTimeout(() => { this.load(); this.refreshing.set(false); }, 20000)),
      error: () => this.refreshing.set(false),
    });
  }

  simulate() {
    if (!this.city.trim() || !this.department.trim() || !this.total || this.total <= 0) {
      this.simError.set('Completa ciudad, departamento y total del pedido.');
      return;
    }
    this.simBusy.set(true); this.simError.set('');
    this.api.suggestCarrier(this.city.trim(), this.department.trim(), this.total).subscribe({
      next: (s) => { this.sim.set(s); this.simBusy.set(false); },
      error: (e: HttpErrorResponse) => {
        this.sim.set(null); this.simBusy.set(false);
        const d = e.error?.detail;
        this.simError.set(typeof d === 'string' ? d : 'No se pudo simular. Intenta de nuevo.');
      },
    });
  }
}
