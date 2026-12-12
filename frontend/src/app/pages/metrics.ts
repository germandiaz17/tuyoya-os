/**
 * Métricas page: the command center. One period (chips or a custom range, kept in the URL as
 * ?from&to) answered by GET /api/metrics: KPI tiles, conversion funnel, daily spend/profit chart
 * (inline SVG), per-product table with a verdict, campaign-to-product assignment and data quality.
 *
 * Why: the owner decides what to scale or stop from his phone, so everything is computed by the
 * backend (see PLAN_METRICS.md) and this page only formats and draws it.
 * Invariants: nothing is computed here except display ratios (funnel steps, chart scale); null
 * metrics render as "—"; percentages from the API are already 0-100 numbers; COP uses `money`.
 * "Actualizar Meta" queues POST /api/metrics/sync and reloads ~15 s later (asynchronous job).
 */

import { Component, OnDestroy, OnInit, computed, inject, signal } from '@angular/core';
import { ActivatedRoute, Router } from '@angular/router';
import { Subscription } from 'rxjs';
import { Api, CampaignMetrics, MetricKey, MetricSet, MetricsReport, ProductMetrics, Verdict } from '../api';
import { Icon } from '../icon';
import { Theme } from '../theme';
import { ago, bogotaToday, fullDate, money, shiftDay } from '../ui';

type Fmt = 'money' | 'int' | 'pct' | 'x' | 'dec';
interface Col { key: MetricKey; label: string; fmt: Fmt; tone?: boolean; meta?: boolean; }

/** Product table columns; `meta` ones only show with the "Ver métricas de Meta" toggle. */
const COLS: Col[] = [
  { key: 'spend', label: 'Gasto', fmt: 'money' },
  { key: 'impressions', label: 'Impresiones', fmt: 'int', meta: true },
  { key: 'reach', label: 'Alcance', fmt: 'int', meta: true },
  { key: 'frequency', label: 'Frecuencia', fmt: 'dec', meta: true },
  { key: 'orders', label: 'Pedidos', fmt: 'int' },
  { key: 'meta_purchases', label: 'Compras Meta', fmt: 'int', meta: true },
  { key: 'delivered', label: 'Entregados', fmt: 'int' },
  { key: 'returned', label: 'Devueltos', fmt: 'int' },
  { key: 'effectiveness', label: 'Efectividad', fmt: 'pct' },
  { key: 'cpm', label: 'CPM', fmt: 'money' },
  { key: 'ctr', label: 'CTR', fmt: 'pct' },
  { key: 'cpc', label: 'CPC', fmt: 'money' },
  { key: 'cpa_order', label: 'CPA pedido', fmt: 'money' },
  { key: 'meta_cpa', label: 'CPA Meta', fmt: 'money', meta: true },
  { key: 'cpa_delivered', label: 'CPA efectivo', fmt: 'money' },
  { key: 'breakeven_cpa', label: 'CPA equilibrio', fmt: 'money' },
  { key: 'roas_real', label: 'ROAS real', fmt: 'x' },
  { key: 'meta_roas', label: 'ROAS Meta', fmt: 'x', meta: true },
  { key: 'profit_real', label: 'Ganancia real', fmt: 'money', tone: true },
  { key: 'profit_projected', label: 'Ganancia proyectada', fmt: 'money', tone: true },
];

const VERDICT_TONE: Record<Verdict, string> = { escalar: 'green', mantener: 'amber', revisar: 'red', 'sin datos': 'gray' };
const ISO = /^\d{4}-\d{2}-\d{2}$/;
const W = 600, H = 170, PAD = 10;

@Component({
  selector: 'app-metrics',
  imports: [Icon],
  styles: [`
    :host { display: block; }
    .periods { display: flex; flex-direction: column; gap: 8px; }
    .range { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
    .range input { width: 150px; }
    .fresh { display: flex; flex-wrap: wrap; gap: 4px 12px; align-items: center; }
    .banner { display: flex; gap: 10px; align-items: flex-start; background: var(--amber-bg); color: var(--amber); border: 1px solid var(--line); border-radius: 10px; padding: 12px 14px; }
    .banner b { color: var(--ink); }
    .banner ol { margin: 4px 0 0; padding-left: 18px; color: var(--ink); }
    .kpis { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
    @media (min-width: 640px) { .kpis { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
    @media (min-width: 1100px) { .kpis { grid-template-columns: repeat(5, minmax(0, 1fr)); } }
    .kpi { display: flex; flex-direction: column; gap: 2px; padding: 12px 14px; min-width: 0; }
    .kpi > span { font-size: 12px; color: var(--muted); }
    .kpi > b { font: 500 22px 'Geist Mono', ui-monospace, monospace; letter-spacing: -0.02em; color: var(--tc, var(--ink)); overflow-wrap: anywhere; }
    .kpi > small { overflow-wrap: anywhere; }
    .kpi.hero { box-shadow: inset 3px 0 0 var(--tc, var(--line-strong)); }
    .funnel { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 4px; text-align: center; }
    .step { display: flex; flex-direction: column; gap: 2px; padding: 8px 2px; border-radius: 8px; background: var(--raised); min-width: 0; }
    .step b { font: 500 14px 'Geist Mono', ui-monospace, monospace; overflow-wrap: anywhere; }
    .step span { font-size: 10.5px; color: var(--muted); }
    .step em { font: normal 500 11px 'Geist Mono', ui-monospace, monospace; color: var(--accent); }
    @media (min-width: 640px) { .step b { font-size: 18px; } .step span { font-size: 12px; } }
    .chart { width: 100%; height: auto; display: block; touch-action: manipulation; }
    .chart .bar { fill: var(--blue); opacity: .55; }
    .chart .bar.sel { opacity: 1; }
    .chart .line { fill: none; stroke: var(--accent); stroke-width: 2.4; stroke-linejoin: round; stroke-linecap: round; vector-effect: non-scaling-stroke; }
    .chart .pt { fill: var(--accent); }
    .chart .zero { stroke: var(--line-strong); stroke-width: 1; stroke-dasharray: 3 3; vector-effect: non-scaling-stroke; }
    .chart .hit { fill: transparent; cursor: pointer; }
    .legend { display: flex; flex-wrap: wrap; gap: 4px 14px; align-items: center; font-size: 12px; color: var(--muted); }
    .legend i { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 5px; vertical-align: -1px; }
    .tip { min-height: 38px; font-size: 12.5px; display: flex; flex-wrap: wrap; gap: 2px 14px; align-items: baseline; }
    .axis { display: flex; justify-content: space-between; font-size: 11px; color: var(--muted); }
    .toggle { display: inline-flex; align-items: center; gap: 8px; font-size: 12.5px; color: var(--ink); cursor: pointer; }
    .toggle input { width: auto; min-height: 0; }
    .pcards { display: flex; flex-direction: column; gap: 10px; }
    .pcard { display: flex; flex-direction: column; gap: 10px; box-shadow: inset 3px 0 0 var(--tc, var(--line-strong)); }
    .hd { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
    .hd h2 { font-size: 14px; overflow-wrap: anywhere; }
    .why { font-size: 12.5px; color: var(--muted); }
    .kvm { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px 12px; }
    .kvm > div { display: flex; flex-direction: column; min-width: 0; }
    .kvm span { font-size: 11.5px; color: var(--muted); }
    .kvm b { font: 500 13px 'Geist Mono', ui-monospace, monospace; overflow-wrap: anywhere; }
    .kvm .metaf span::after { content: ' · Meta'; color: var(--blue); }
    .ptable { display: none; }
    @media (min-width: 900px) { .pcards { display: none; } .ptable { display: block; } }
    .tbl.wide { min-width: 1200px; }
    .tbl.wide tbody tr, .tbl.camp tbody tr { cursor: default; }
    .tbl.camp { min-width: 720px; }
    .tbl td.num, .tbl th.num { font-family: 'Geist Mono', ui-monospace, monospace; white-space: nowrap; }
    .tbl th.metac { color: var(--blue); }
    .tbl .pname { font-weight: 500; min-width: 150px; }
    .tbl tr.total td { font-weight: 600; background: var(--raised); }
    .tbl tr.warn td { background: var(--amber-bg); }
    .pos { color: var(--green); } .neg { color: var(--red); }
    .camps-m { display: flex; flex-direction: column; gap: 8px; }
    .camp { display: flex; flex-direction: column; gap: 6px; }
    .camp.warn { box-shadow: inset 3px 0 0 var(--amber); background: var(--amber-bg); }
    .camp .hd small { white-space: nowrap; }
    .campt { display: none; }
    @media (min-width: 900px) { .camps-m { display: none; } .campt { display: block; } }
    select.assign { min-width: 150px; }
    .ul { margin: 0; padding-left: 18px; display: flex; flex-direction: column; gap: 4px; }
    .skels { display: flex; flex-direction: column; gap: 12px; }
  `],
  template: `
    <main class="page">
      <header class="top bar">
        <div>
          <h1>Métricas</h1>
          <small>Ventas, resultado en Dropi y gasto en Meta, por producto</small>
        </div>
        <div class="top-actions">
          <button class="sm" (click)="syncMeta()" [disabled]="syncing()">
            <app-icon name="refresh" [size]="15" />{{ syncing() ? 'Actualizando…' : 'Actualizar Meta' }}
          </button>
          <button class="icon-btn only-mobile" [attr.aria-label]="theme.current() === 'dark' ? 'Tema claro' : 'Tema oscuro'" (click)="theme.toggle()">
            <app-icon [name]="theme.current() === 'dark' ? 'sun' : 'moon'" [size]="17" />
          </button>
        </div>
      </header>

      <section class="periods" aria-label="Periodo">
        <div class="seg" role="group" aria-label="Periodo rápido">
          @for (p of presets(); track p.key) {
            <button [class.on]="active() === p.key" (click)="go(p.from, p.to)">{{ p.label }}</button>
          }
          <button [class.on]="active() === 'custom'" (click)="showCustom.set(!showCustom())">Rango</button>
        </div>
        @if (showCustom() || active() === 'custom') {
          <div class="range">
            <input type="date" [value]="from()" (change)="setFrom($any($event.target).value)" aria-label="Desde" />
            <span class="sub">a</span>
            <input type="date" [value]="to()" (change)="setTo($any($event.target).value)" aria-label="Hasta" />
          </div>
        }
        @if (report(); as r) {
          <div class="fresh sub">
            <span>Meta: {{ freshness(r.sources.meta_synced_at) }}</span>
            <span>Dropi: {{ freshness(r.sources.dropi_synced_at) }}</span>
            @if (r.sources.orders_last_at) { <span [title]="fullDate(r.sources.orders_last_at)">Último pedido: {{ ago(r.sources.orders_last_at) }}</span> }
          </div>
        }
      </section>

      @if (error()) { <p class="toast err" role="alert">No se pudieron leer las métricas. Intenta de nuevo en un momento.</p> }

      @if (!report()) {
        @if (!error()) {
          <div class="skels" aria-busy="true" aria-label="Cargando métricas">
            <span class="skel" style="height:90px"></span><span class="skel" style="height:90px"></span><span class="skel" style="height:200px"></span>
          </div>
        }
      } @else {
        @let r = report()!;
        @let t = r.totals;

        @if (!r.sources.meta_configured) {
          <div class="banner" role="status">
            <app-icon name="alert" [size]="16" />
            <div>
              <b>Conecta Meta para ver gasto y ganancia real</b>
              <ol>
                <li>En Business Manager crea un usuario del sistema con permiso <span class="mono">ads_read</span> sobre la cuenta de anuncios.</li>
                <li>Genera su token y pégalo en el <span class="mono">.env</span> como <span class="mono">META_ADS_TOKEN</span>.</li>
                <li>Reinicia TuyOS y toca «Actualizar Meta».</li>
              </ol>
            </div>
          </div>
        }

        <section class="kpis" aria-label="Indicadores" [style.opacity]="loading() ? .6 : 1">
          <div class="card kpi"><span>Ventas totales</span><b>{{ fmt(t.revenue, 'money') }}</b><small class="sub">{{ fmt(t.orders, 'int') }} pedidos</small></div>
          <div class="card kpi t-green"><span>Ventas efectivas</span><b>{{ fmt(t.revenue_delivered, 'money') }}</b><small class="sub">{{ fmt(t.delivered, 'int') }} entregados</small></div>
          <div class="card kpi t-red"><span>Devoluciones</span><b>{{ fmt(t.returned, 'int') }}</b><small class="sub">{{ t.return_rate == null ? 'Sin cierres aún' : fmt(t.return_rate, 'pct') + ' de los cerrados' }}</small></div>
          <div class="card kpi t-blue"><span>En camino</span><b>{{ fmt(t.in_transit, 'int') }}</b><small class="sub">{{ fmt(t.pending, 'int') }} por despachar</small></div>
          <div class="card kpi"><span>Gasto Meta</span><b>{{ fmt(t.spend, 'money') }}</b>
            <small class="sub">{{ r.unassigned.spend > 0 ? fmt(r.unassigned.spend, 'money') + ' sin asignar' : 'Todo asignado' }}</small></div>
          <div class="card kpi hero t-{{ sign(t.profit_real) }}"><span>Ganancia real</span><b>{{ fmt(t.profit_real, 'money') }}</b><small class="sub">Solo pedidos ya cerrados</small></div>
          <div class="card kpi hero t-{{ sign(t.profit_projected) }}"><span>Ganancia proyectada</span><b>{{ fmt(t.profit_projected, 'money') }}</b><small class="sub">Incluye lo que va en camino</small></div>
          <div class="card kpi"><span>ROAS real</span><b>{{ fmt(t.roas_real, 'x') }}</b><small class="sub">Meta dice {{ fmt(t.meta_roas, 'x') }}</small></div>
          <div class="card kpi hero t-{{ cpaTone(t) }}"><span>CPA efectivo</span><b>{{ fmt(t.cpa_delivered, 'money') }}</b><small class="sub">Equilibrio: {{ fmt(t.breakeven_cpa, 'money') }}</small></div>
        </section>

        <section class="stack" aria-label="Embudo">
          <h2>Embudo</h2>
          <div class="card funnel">
            @for (s of funnel(); track s.label) {
              <div class="step"><b>{{ s.value }}</b><span>{{ s.label }}</span>@if (s.rate) { <em>{{ s.rate }}</em> }</div>
            }
          </div>
        </section>

        <section class="stack" aria-label="Gráfica diaria">
          <h2>Día a día</h2>
          <div class="card stack">
            <div class="legend">
              <span><i style="background: var(--blue); opacity: .55"></i>Gasto Meta</span>
              <span><i style="background: var(--accent)"></i>Ganancia real</span>
            </div>
            <div class="tip" aria-live="polite">
              @if (picked(); as d) {
                <b>{{ dayLabel(d.date) }}</b>
                <span>Gasto {{ fmt(d.spend, 'money') }}</span>
                <span [class.pos]="d.profit_real > 0" [class.neg]="d.profit_real < 0">Ganancia {{ fmt(d.profit_real, 'money') }}</span>
                <span>{{ d.orders }} pedidos · {{ d.delivered }} entregados · {{ d.returned }} devueltos</span>
                <span>Ventas {{ fmt(d.revenue, 'money') }}</span>
              } @else {
                <span class="sub">Toca o pasa el cursor sobre un día para ver el detalle.</span>
              }
            </div>
            @if (chart(); as c) {
              <svg class="chart" [attr.viewBox]="'0 0 ' + W + ' ' + H" role="img" aria-label="Gasto en Meta y ganancia real por día" (mouseleave)="sel.set(null)">
                <line class="zero" x1="0" [attr.x2]="W" [attr.y1]="c.zero" [attr.y2]="c.zero" />
                @for (b of c.bars; track b.i) {
                  <rect class="bar" [class.sel]="sel() === b.i" [attr.x]="b.x" [attr.y]="b.y" [attr.width]="b.w" [attr.height]="b.h" rx="2" />
                }
                @if (c.points.length > 1) { <polyline class="line" [attr.points]="c.polyline" /> }
                @for (p of c.points; track p.i) { <circle class="pt" [attr.cx]="p.x" [attr.cy]="p.y" [attr.r]="sel() === p.i ? 5 : 3" /> }
                @for (b of c.bars; track b.i) {
                  <rect class="hit" [attr.x]="b.cx" y="0" [attr.width]="b.cw" [attr.height]="H" (mouseenter)="sel.set(b.i)" (click)="sel.set(b.i)" />
                }
              </svg>
              <div class="axis"><span>{{ dayShort(r.daily[0].date) }}</span><span>{{ dayShort(r.daily[r.daily.length - 1].date) }}</span></div>
            } @else {
              <p class="sub">No hay datos diarios en este periodo.</p>
            }
          </div>
        </section>

        <section class="stack" aria-label="Productos">
          <div class="sec-head">
            <h2>Por producto</h2>
            <label class="toggle"><input type="checkbox" [checked]="showMeta()" (change)="showMeta.set($any($event.target).checked)" />Ver métricas de Meta</label>
          </div>
          @if (!r.products.length) {
            <div class="card empty-state"><b>Sin datos de productos</b><span>No hay pedidos ni gasto en este periodo.</span></div>
          } @else {
            <div class="pcards">
              @for (p of r.products; track p.key) {
                <article class="card pcard t-{{ vtone(p.verdict) }}">
                  <div class="hd">
                    <h2>{{ p.name }}</h2>
                    <span class="pill t-{{ vtone(p.verdict) }}">{{ cap(p.verdict) }}</span>
                  </div>
                  @if (p.verdict_reason) { <p class="why">{{ p.verdict_reason }}</p> }
                  <div class="kvm">
                    @for (c of cols(); track c.key) {
                      <div [class.metaf]="c.meta"><span>{{ c.label }}</span><b [class.pos]="c.tone && (p[c.key] ?? 0) > 0" [class.neg]="c.tone && (p[c.key] ?? 0) < 0">{{ fmt(p[c.key], c.fmt) }}</b></div>
                    }
                  </div>
                </article>
              }
              <article class="card pcard">
                <div class="hd"><h2>Total</h2></div>
                <div class="kvm">
                  @for (c of cols(); track c.key) {
                    <div [class.metaf]="c.meta"><span>{{ c.label }}</span><b [class.pos]="c.tone && (t[c.key] ?? 0) > 0" [class.neg]="c.tone && (t[c.key] ?? 0) < 0">{{ fmt(t[c.key], c.fmt) }}</b></div>
                  }
                </div>
              </article>
            </div>
            <div class="card tbl-wrap ptable">
              <table class="tbl wide">
                <thead>
                  <tr>
                    <th>Producto</th>
                    @for (c of cols(); track c.key) { <th class="num" [class.metac]="c.meta">{{ c.label }}</th> }
                  </tr>
                </thead>
                <tbody>
                  @for (p of r.products; track p.key) {
                    <tr>
                      <td class="pname">
                        {{ p.name }}
                        <div><span class="pill t-{{ vtone(p.verdict) }}">{{ cap(p.verdict) }}</span></div>
                        @if (p.verdict_reason) { <small class="sub">{{ p.verdict_reason }}</small> }
                      </td>
                      @for (c of cols(); track c.key) {
                        <td class="num" [class.pos]="c.tone && (p[c.key] ?? 0) > 0" [class.neg]="c.tone && (p[c.key] ?? 0) < 0">{{ fmt(p[c.key], c.fmt) }}</td>
                      }
                    </tr>
                  }
                  <tr class="total">
                    <td>Total</td>
                    @for (c of cols(); track c.key) {
                      <td class="num" [class.pos]="c.tone && (t[c.key] ?? 0) > 0" [class.neg]="c.tone && (t[c.key] ?? 0) < 0">{{ fmt(t[c.key], c.fmt) }}</td>
                    }
                  </tr>
                </tbody>
              </table>
            </div>
          }
        </section>

        <section class="stack" aria-label="Campañas">
          <div class="sec-head">
            <h2>Campañas</h2>
            @if (r.unassigned.spend > 0) { <small class="err">{{ fmt(r.unassigned.spend, 'money') }} sin asignar en {{ r.unassigned.campaigns }} {{ r.unassigned.campaigns === 1 ? 'campaña' : 'campañas' }}</small> }
          </div>
          @if (!r.campaigns.length) {
            <div class="card empty-state"><b>Sin campañas en este periodo</b><span>Cuando Meta tenga gasto, aparecen aquí para asignarlas a un producto.</span></div>
          } @else {
            <div class="camps-m">
              @for (c of r.campaigns; track c.id) {
                <article class="card camp" [class.warn]="isUnassigned(c)">
                  <div class="hd"><span class="title">{{ c.name }}</span><small class="mono">{{ fmt(c.spend, 'money') }}</small></div>
                  <small class="sub">{{ fmt(c.impressions, 'int') }} impr. · {{ fmt(c.link_clicks, 'int') }} clics · {{ fmt(c.meta_purchases, 'int') }} compras · CPA Meta {{ fmt(c.meta_cpa, 'money') }}</small>
                  <select class="assign" [value]="selValue(c)" [disabled]="saving().has(c.id)" (change)="assign(c, $any($event.target).value)" [attr.aria-label]="'Producto de ' + c.name">
                    @for (o of options(r); track o.value) { <option [value]="o.value" [selected]="o.value === selValue(c)">{{ o.label }}</option> }
                  </select>
                </article>
              }
            </div>
            <div class="card tbl-wrap campt">
              <table class="tbl camp">
                <thead><tr><th>Campaña</th><th class="num">Gasto</th><th class="num">Impr.</th><th class="num">Clics</th><th class="num">CTR</th><th class="num">CPM</th><th class="num">CPC</th><th class="num">Compras</th><th class="num">CPA Meta</th><th>Producto</th></tr></thead>
                <tbody>
                  @for (c of r.campaigns; track c.id) {
                    <tr [class.warn]="isUnassigned(c)">
                      <td class="pname">{{ c.name }}<div><small class="sub">{{ c.source === 'manual' ? 'Asignada a mano' : c.source === 'auto' ? 'Automática' : 'Sin regla' }}</small></div></td>
                      <td class="num">{{ fmt(c.spend, 'money') }}</td><td class="num">{{ fmt(c.impressions, 'int') }}</td><td class="num">{{ fmt(c.link_clicks, 'int') }}</td>
                      <td class="num">{{ fmt(c.ctr, 'pct') }}</td><td class="num">{{ fmt(c.cpm, 'money') }}</td><td class="num">{{ fmt(c.cpc, 'money') }}</td>
                      <td class="num">{{ fmt(c.meta_purchases, 'int') }}</td><td class="num">{{ fmt(c.meta_cpa, 'money') }}</td>
                      <td>
                        <select class="assign" [value]="selValue(c)" [disabled]="saving().has(c.id)" (change)="assign(c, $any($event.target).value)" [attr.aria-label]="'Producto de ' + c.name">
                          @for (o of options(r); track o.value) { <option [value]="o.value" [selected]="o.value === selValue(c)">{{ o.label }}</option> }
                        </select>
                      </td>
                    </tr>
                  }
                </tbody>
              </table>
            </div>
          }
          @if (assignError()) { <p class="toast err" role="alert">No se pudo guardar la asignación. Intenta de nuevo.</p> }
        </section>

        <section class="stack" aria-label="Calidad de los datos">
          <h2>Calidad de los datos</h2>
          <div class="card stack">
            <p class="sub">
              {{ r.data_quality.missing_cost_orders }} pedidos sin costo conocido ·
              {{ r.data_quality.estimated_freight_orders }} con flete estimado ·
              {{ r.data_quality.unmapped_lines }} líneas sin producto
            </p>
            @if (r.data_quality.warnings.length || r.notes.length) {
              <ul class="ul">
                @for (w of r.data_quality.warnings; track w) { <li class="err">{{ w }}</li> }
                @for (n of r.notes; track n) { <li class="sub">{{ n }}</li> }
              </ul>
            }
          </div>
        </section>
      }
    </main>
  `,
})
export class MetricsPage implements OnInit, OnDestroy {
  private api = inject(Api);
  private route = inject(ActivatedRoute);
  private router = inject(Router);
  protected theme = inject(Theme);
  protected ago = ago;
  protected fullDate = fullDate;
  protected W = W;
  protected H = H;

  report = signal<MetricsReport | null>(null);
  error = signal(false);
  loading = signal(false);
  syncing = signal(false);
  showMeta = signal(false);
  showCustom = signal(false);
  sel = signal<number | null>(null);
  saving = signal<Set<string>>(new Set());
  assignError = signal(false);
  from = signal(shiftDay(bogotaToday(), -6));
  to = signal(bogotaToday());

  private timers: ReturnType<typeof setTimeout>[] = [];
  private sub?: Subscription;
  private seq = 0;

  presets = computed(() => {
    const t = bogotaToday();
    return [
      { key: 'today', label: 'Hoy', from: t, to: t },
      { key: 'yesterday', label: 'Ayer', from: shiftDay(t, -1), to: shiftDay(t, -1) },
      { key: '7', label: '7 días', from: shiftDay(t, -6), to: t },
      { key: '30', label: '30 días', from: shiftDay(t, -29), to: t },
      { key: 'month', label: 'Este mes', from: t.slice(0, 8) + '01', to: t },
    ];
  });
  active = computed(() => this.presets().find((p) => p.from === this.from() && p.to === this.to())?.key ?? 'custom');
  cols = computed(() => COLS.filter((c) => !c.meta || this.showMeta()));
  picked = computed(() => { const i = this.sel(); return i == null ? null : this.report()?.daily[i] ?? null; });

  /** Funnel steps with the conversion % from the previous step. */
  funnel = computed(() => {
    const t = this.report()?.totals;
    if (!t) return [];
    const steps: [string, number | null][] = [
      ['Impresiones', t.impressions], ['Clics', t.link_clicks], ['Pedidos', t.orders], ['Despachados', t.shipped], ['Entregados', t.delivered],
    ];
    return steps.map(([label, v], i) => {
      const prev = i ? steps[i - 1][1] : null;
      const rate = i && prev ? `${(((v ?? 0) / prev) * 100).toLocaleString('es-CO', { maximumFractionDigits: 1 })} %` : '';
      return { label, value: this.fmt(v, 'int'), rate };
    });
  });

  /** Geometry of the SVG chart: spend bars and a profit line on one COP scale with a zero baseline. */
  chart = computed(() => {
    const d = this.report()?.daily ?? [];
    if (!d.length) return null;
    const hi = Math.max(1, ...d.map((x) => Math.max(x.spend, x.profit_real)));
    const lo = Math.min(0, ...d.map((x) => x.profit_real));
    const span = hi - lo;
    const y = (v: number) => PAD + (1 - (v - lo) / span) * (H - 2 * PAD);
    const zero = y(0);
    const cw = W / d.length;
    const bw = Math.min(cw * 0.6, 48);
    const bars = d.map((x, i) => {
      const top = y(x.spend);
      return { i, x: cw * i + (cw - bw) / 2, w: bw, y: top, h: Math.max(0, zero - top), cx: cw * i, cw };
    });
    const points = d.map((x, i) => ({ i, x: cw * i + cw / 2, y: y(x.profit_real) }));
    return { zero, bars, points, polyline: points.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' ') };
  });

  ngOnInit() {
    this.sub = this.route.queryParamMap.subscribe((q) => {
      const f = q.get('from'), t = q.get('to');
      if (f && t && ISO.test(f) && ISO.test(t) && f <= t) {
        this.from.set(f); this.to.set(t);
        if (this.active() === 'custom') this.showCustom.set(true);
        this.load();
      } else {
        const p = this.presets()[2];
        this.go(p.from, p.to);
      }
    });
  }
  ngOnDestroy() { this.sub?.unsubscribe(); this.timers.forEach(clearTimeout); }

  go(from: string, to: string) {
    this.showCustom.set(false);
    this.router.navigate([], { relativeTo: this.route, queryParams: { from, to }, replaceUrl: true });
  }
  setFrom(v: string) { if (ISO.test(v)) this.go2(v, v > this.to() ? v : this.to()); }
  setTo(v: string) { if (ISO.test(v)) this.go2(v < this.from() ? v : this.from(), v); }
  private go2(from: string, to: string) {
    this.router.navigate([], { relativeTo: this.route, queryParams: { from, to }, replaceUrl: true });
  }

  protected fmt(v: number | null | undefined, f: Fmt): string {
    if (v == null) return '—';
    switch (f) {
      case 'money': return v < 0 ? '−' + money(-v) : money(v);
      case 'pct': return v.toLocaleString('es-CO', { maximumFractionDigits: 1 }) + ' %';
      case 'x': return v.toLocaleString('es-CO', { maximumFractionDigits: 2 }) + 'x';
      case 'dec': return v.toLocaleString('es-CO', { maximumFractionDigits: 2 });
      default: return Math.round(v).toLocaleString('es-CO');
    }
  }
  protected sign(v: number | null | undefined): string { return v == null || v === 0 ? 'gray' : v > 0 ? 'green' : 'red'; }
  protected cpaTone(t: MetricSet): string {
    if (t.cpa_delivered == null || t.breakeven_cpa == null) return 'gray';
    return t.cpa_delivered <= t.breakeven_cpa ? 'green' : 'red';
  }
  protected vtone = (v: Verdict) => VERDICT_TONE[v] ?? 'gray';
  protected cap = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);
  protected freshness(iso: string | null) { return iso ? ago(iso) : 'sin datos'; }
  protected dayLabel(d: string) {
    const [y, m, dd] = d.split('-').map(Number);
    return new Date(y, m - 1, dd).toLocaleDateString('es-CO', { weekday: 'short', day: 'numeric', month: 'short' }).replace(/\./g, '');
  }
  protected dayShort(d: string) { return d.slice(8) + '/' + d.slice(5, 7); }

  protected isUnassigned(c: CampaignMetrics): boolean { return !c.product_key || c.product_key === 'sin_asignar'; }
  protected selValue(c: CampaignMetrics): string { return this.isUnassigned(c) ? '' : c.product_key!; }
  protected options(r: MetricsReport): { value: string; label: string }[] {
    const names = new Map<string, string>(r.products.map((p: ProductMetrics) => [p.key, p.name]));
    return [
      { value: '', label: 'Sin asignar' },
      ...r.product_keys.map((k) => ({ value: k, label: names.get(k) ?? this.cap(k) })),
      { value: 'ignore', label: 'Ignorar' },
    ];
  }

  assign(c: CampaignMetrics, value: string) {
    this.assignError.set(false);
    this.saving.update((s) => new Set(s).add(c.id));
    this.api.setCampaignProduct(c.id, value === '' ? null : value).subscribe({
      next: () => { this.done(c.id); this.load(); },
      error: () => { this.done(c.id); this.assignError.set(true); this.load(); },
    });
  }
  private done(id: string) { this.saving.update((s) => { const n = new Set(s); n.delete(id); return n; }); }

  syncMeta() {
    this.syncing.set(true);
    this.api.syncMeta().subscribe({
      next: () => this.timers.push(setTimeout(() => { this.load(); this.syncing.set(false); }, 15000)),
      error: () => this.syncing.set(false),
    });
  }

  private load() {
    const n = ++this.seq;
    this.loading.set(true);
    this.api.metrics(this.from(), this.to()).subscribe({
      next: (r) => { if (n !== this.seq) return; this.report.set(r); this.error.set(false); this.loading.set(false); this.sel.set(null); },
      error: () => { if (n !== this.seq) return; this.error.set(true); this.loading.set(false); },
    });
  }
}
