/**
 * "Primeros pasos" checklist on the Hoy page: one row per integration (Dropi, WhatsApp, Shopify,
 * Claude) from GET /api/integrations, marked connected, simulated (demo) or missing.
 * The owner can dismiss it; the choice is kept in localStorage.
 */

import { Component, OnInit, computed, inject, signal } from '@angular/core';
import { RouterLink } from '@angular/router';
import { Api, Integration } from './api';
import { Icon } from './icon';

const KEY = 'tuyos_onboarding_done';

interface Item { key: string; label: string; state: 'ok' | 'sim' | 'off'; optional?: boolean; }

@Component({
  selector: 'app-onboarding',
  imports: [RouterLink, Icon],
  styles: [`
    :host { display: block; }
    .ob { display: flex; flex-direction: column; gap: 10px; }
    .ob-hd { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
    .ob-hd h2 { font-size: 15px; margin-right: auto; }
    .it { display: flex; align-items: center; gap: 10px; padding: 7px 0; border-bottom: 1px solid var(--line); }
    .it:last-of-type { border-bottom: 0; }
    .chk { width: 20px; height: 20px; border-radius: 10px; display: inline-flex; align-items: center; justify-content: center; background: var(--gray-bg); color: var(--muted); flex-shrink: 0; }
    .chk.ok { background: var(--green-bg); color: var(--green); }
    .chk.sim { background: var(--amber-bg); color: var(--amber); }
    .lbl { flex: 1; min-width: 0; }
    .acts { display: flex; gap: 8px; flex-wrap: wrap; }
    @media (max-width: 639px) { .acts button, .acts a { flex: 1 1 100%; min-height: 40px; } }
  `],
  template: `
    @if (show()) {
      <section class="card ob" aria-label="Primeros pasos">
        <div class="ob-hd">
          <h2>Primeros pasos</h2>
          @if (api.demo()) { <span class="pill t-amber">Modo demo</span> }
        </div>
        @for (i of items(); track i.key) {
          <div class="it">
            <span class="chk" [class.ok]="i.state === 'ok'" [class.sim]="i.state === 'sim'">
              @if (i.state !== 'off') { <app-icon name="check" [size]="13" [stroke]="2.4" /> }
            </span>
            <span class="lbl">{{ i.label }}@if (i.optional) { <span class="sub"> (opcional)</span> }</span>
            @if (i.state === 'sim') { <span class="pill t-amber">Simulado</span> }
            @else if (i.state === 'ok') { <span class="pill t-green">Listo</span> }
            @else { <a routerLink="/integraciones">Conectar</a> }
          </div>
        }
        <div class="acts">
          @if (api.demo()) { <a class="btn primary" routerLink="/demo"><app-icon name="play" [size]="15" />Abrir panel demo</a> }
          <button (click)="close()">Listo</button>
        </div>
      </section>
    }
  `,
})
export class Onboarding implements OnInit {
  protected api = inject(Api);
  private done = signal(this.read());
  private list = signal<Integration[] | null>(null);
  private failed = signal(false);

  items = computed<Item[]>(() => {
    const l = this.list() ?? [];
    const st = (key: string): Item['state'] => {
      const i = l.find((x) => x.key === key);
      return i?.connected ? (i.simulated ? 'sim' : 'ok') : 'off';
    };
    const name: Record<string, string> = { dropi: 'Dropi MCP', whatsapp: 'WhatsApp', shopify: 'Shopify', claude: 'Claude' };
    return [
      { key: 'backend', label: 'Backend en línea', state: this.failed() ? 'off' : 'ok' } as Item,
      ...['dropi', 'whatsapp', 'shopify', 'claude'].map((k) => ({ key: k, label: name[k], state: st(k), optional: k === 'claude' }) as Item),
    ];
  });
  show = computed(() => {
    if (this.done() || this.list() === null) return false;
    return !!this.api.demo() || this.items().some((i) => i.state === 'off' && !i.optional);
  });

  ngOnInit() {
    if (this.done()) return;
    this.api.integrations().subscribe({
      next: (l) => this.list.set(l),
      error: () => { this.failed.set(true); this.list.set([]); },
    });
  }

  close() {
    try { localStorage.setItem(KEY, '1'); } catch { /* private mode */ }
    this.done.set(true);
  }

  private read() {
    try { return localStorage.getItem(KEY) === '1'; } catch { return false; }
  }
}
