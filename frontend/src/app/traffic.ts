/**
 * Profitability traffic light ("semáforo"): shared indicator and filter used by every order list.
 * green = passes the flow without human intervention, yellow = needs review/data, red = not a
 * prospect to dispatch. `null`/undefined means the order has not been evaluated yet (neutral).
 * Never color-only: each level has its own shape and a text label.
 */

import { Component, computed, input, model } from '@angular/core';

export type Traffic = 'green' | 'yellow' | 'red';
export type TrafficFilterValue = '' | Traffic;

export const TRAFFIC_LEVELS: Traffic[] = ['green', 'yellow', 'red'];
export const TRAFFIC_LABEL: Record<Traffic, string> = { green: 'Verde', yellow: 'Amarillo', red: 'Rojo' };
const TONE: Record<Traffic, string> = { green: 'green', yellow: 'amber', red: 'red' };

export const asTraffic = (v: unknown): Traffic | null => (v === 'green' || v === 'yellow' || v === 'red' ? v : null);
export const trafficTone = (v: unknown) => { const t = asTraffic(v); return t ? TONE[t] : 'gray'; };

/** Keeps the orders whose traffic matches `level`; '' keeps all. */
export function byTraffic<T extends { traffic?: Traffic | null }>(list: T[], level: TrafficFilterValue): T[] {
  return level ? list.filter((o) => o.traffic === level) : list;
}

/** Margin/profit in COP; negative values keep their sign: "-$4.200". */
export const copSigned = (v: number) => (v < 0 ? '-' : '') + '$' + Math.abs(Math.round(v)).toLocaleString('es-CO');

@Component({
  selector: 'app-traffic',
  template: `
    <span class="tf t-{{ tone() }}" [class.none]="!lvl()" role="img" [attr.aria-label]="aria()" [title]="tip()">
      <svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true">
        @switch (lvl()) {
          @case ('green') { <circle cx="6" cy="6" r="5" fill="currentColor" /> }
          @case ('yellow') { <path d="M6 1L11.2 10.5H.8z" fill="currentColor" /> }
          @case ('red') { <rect x="1.5" y="1.5" width="9" height="9" rx="1.5" fill="currentColor" /> }
          @default { <path d="M2.5 6h7" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" /> }
        }
      </svg>
      @if (showLabel()) { <span class="tl">{{ text() }}</span> }
    </span>
  `,
  styles: [`
    :host { display: inline-flex; vertical-align: middle; }
    .tf { display: inline-flex; align-items: center; gap: 5px; color: var(--tc, var(--gray)); font-size: 12px; font-weight: 500; white-space: nowrap; line-height: 1; }
    .tf svg { flex-shrink: 0; }
    .tf .tl { color: var(--ink); }
    .tf.none, .tf.none .tl { color: var(--muted); font-weight: 400; }
  `],
})
export class TrafficDot {
  level = input<Traffic | null | undefined>(null);
  reason = input<string | null | undefined>('');
  /** Show the text label next to the shape (default); false = compact shape only (label stays in aria-label/title). */
  label = input(true);

  protected lvl = computed(() => asTraffic(this.level()));
  protected tone = computed(() => trafficTone(this.level()));
  protected showLabel = computed(() => this.label() || !this.lvl());
  protected text = computed(() => { const l = this.lvl(); return l ? TRAFFIC_LABEL[l] : '—'; });
  protected tip = computed(() => {
    const l = this.lvl();
    const r = (this.reason() ?? '').trim();
    return l ? `Semáforo ${TRAFFIC_LABEL[l].toLowerCase()}${r ? ': ' + r : ''}` : 'Semáforo: sin evaluar';
  });
  protected aria = computed(() => this.tip());
}

@Component({
  selector: 'app-traffic-filter',
  template: `
    <div class="seg" role="group" [attr.aria-label]="'Filtrar por semáforo'">
      <button type="button" [class.on]="value() === ''" [attr.aria-pressed]="value() === ''" (click)="value.set('')">
        Todos@if (counts()) { <span class="n"> {{ total() }}</span> }
      </button>
      @for (l of levels; track l) {
        <button type="button" [class.on]="value() === l" [attr.aria-pressed]="value() === l" (click)="value.set(l)">
          <app-traffic [level]="l" />@if (counts(); as c) { <span class="n">{{ c[l] ?? 0 }}</span> }
        </button>
      }
    </div>
  `,
  styles: [`
    .seg button { display: inline-flex; align-items: center; gap: 6px; }
  `],
  imports: [TrafficDot],
})
export class TrafficFilter {
  value = model<TrafficFilterValue>('');
  /** Optional counts per level; omit to hide numbers. */
  counts = input<Record<string, number> | null | undefined>(null);
  protected levels = TRAFFIC_LEVELS;
  protected total = computed(() => { const c = this.counts(); return c ? TRAFFIC_LEVELS.reduce((n, l) => n + (c[l] ?? 0), 0) : 0; });
}
