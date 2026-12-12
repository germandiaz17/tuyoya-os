/**
 * App shell: side nav on desktop, tab bar on phones, router outlet and two banners.
 * - Alert banner: integration alerts from /api/integrations/alerts (e.g. Dropi session down),
 *   reloaded on every navigation and every 60 s while logged in.
 * - Demo banner: shown when /api/demo/info answers (DEMO_MODE=true on the backend).
 * Also hosts the command palette and the push-notification buttons.
 */

import { Component, computed, effect, inject } from '@angular/core';
import { filter } from 'rxjs';
import { NavigationEnd, Router, RouterLink, RouterLinkActive, RouterOutlet } from '@angular/router';
import { Api } from './api';
import { Icon } from './icon';
import { Logo } from './logo';
import { Palette, PaletteComponent } from './palette';
import { Notifications } from './notifications';
import { Theme } from './theme';

const LINKS = [
  { path: '/resumen', icon: 'home', label: 'Hoy' },
  { path: '/pedidos', icon: 'box', label: 'Pedidos' },
  { path: '/chats', icon: 'chat', label: 'Chats' },
  { path: '/stock', icon: 'thermo', label: 'Stock' },
  { path: '/transportadoras', icon: 'truck', label: 'Transportadoras' },
  { path: '/metrics', icon: 'chart', label: 'Métricas' },
  { path: '/tablero', icon: 'board', label: 'Tablero' },
  { path: '/integraciones', icon: 'plug', label: 'Integraciones' },
];

@Component({
  selector: 'app-root',
  imports: [RouterOutlet, RouterLink, RouterLinkActive, Icon, Logo, PaletteComponent],
  template: `
    @if (api.loggedIn()) {
      <div class="shell">
        <nav class="side" aria-label="Navegación">
          <app-logo [size]="30" class="side-logo" />
          <button class="side-btn" (click)="palette.open()" aria-label="Buscar" data-tip="Buscar · Ctrl K">
            <app-icon name="search" [size]="18" />
          </button>
          @for (l of links(); track l.path) {
            <a [routerLink]="l.path" routerLinkActive="on" [attr.aria-label]="l.label" [attr.data-tip]="l.label">
              <app-icon [name]="l.icon" [size]="18" />
            </a>
          }
          <div class="side-foot">
            <button class="side-btn" (click)="theme.toggle()" [attr.aria-label]="themeLabel()" [attr.data-tip]="themeLabel()">
              <app-icon [name]="theme.current() === 'dark' ? 'sun' : 'moon'" [size]="18" />
            </button>
            @if (push.supported && push.state() === 'off') {
              <button class="side-btn" (click)="push.enable()" aria-label="Activar avisos" data-tip="Activar avisos">
                <app-icon name="bell" [size]="18" /><i class="alert-dot"></i>
              </button>
            }
            @if (push.state() === 'on') {
              <button class="side-btn" (click)="push.test()" aria-label="Aviso de prueba" data-tip="Aviso de prueba">
                <app-icon name="bell" [size]="18" />
              </button>
            }
            <button class="side-btn" (click)="api.logout()" aria-label="Salir" data-tip="Salir">
              <app-icon name="logout" [size]="18" />
            </button>
          </div>
        </nav>
        <div class="content">
          @for (a of api.alerts(); track a.key) {
            <div class="alert-banner" role="alert">
              <app-icon name="alert" [size]="15" />
              <span class="txt">{{ a.message }}</span>
              @if (a.action_url) { <a [routerLink]="a.action_url">Reconectar</a> }
            </div>
          }
          @if (api.demo()) {
            <div class="demo-banner" role="status">
              <app-icon name="flask" [size]="15" />
              <span class="txt"><b>Modo demo</b> · datos de ejemplo. <span class="long">Nada sale a Dropi, WhatsApp ni Shopify.</span></span>
              <a routerLink="/demo">Abrir panel demo</a>
            </div>
          }
          <router-outlet />
        </div>
        <nav class="tabbar" aria-label="Secciones" [style.grid-template-columns]="'repeat(' + links().length + ', minmax(0, 1fr))'">
          @for (l of links(); track l.path) {
            <a [routerLink]="l.path" routerLinkActive="on"><app-icon [name]="l.icon" [size]="20" />{{ l.label }}</a>
          }
        </nav>
      </div>
      <app-palette />
    } @else {
      <router-outlet />
    }
  `,
  styles: [`
    .side-logo { margin-bottom: 10px; }
    .alert-banner { position: sticky; top: 0; z-index: 21; display: flex; align-items: center; gap: 8px; padding: 6px 14px; font-size: 12.5px; background: var(--red-bg); color: var(--red); border-bottom: 1px solid var(--line); }
    .alert-banner .txt { flex: 1; min-width: 0; overflow-wrap: anywhere; }
    .alert-banner a { white-space: nowrap; font-weight: 600; color: inherit; text-decoration: underline; }
    .demo-banner { position: sticky; top: 0; z-index: 20; display: flex; align-items: center; gap: 8px; padding: 6px 14px; font-size: 12.5px; background: var(--amber-bg); color: var(--amber); border-bottom: 1px solid var(--line); }
    .demo-banner .txt { flex: 1; min-width: 0; }
    .demo-banner a { white-space: nowrap; font-weight: 600; color: inherit; text-decoration: underline; }
    @media (max-width: 639px) { .demo-banner .long { display: none; } }
  `],
})
export class App {
  protected api = inject(Api);
  protected push = inject(Notifications);
  protected theme = inject(Theme);
  protected palette = inject(Palette);
  private router = inject(Router);
  protected links = computed(() => (this.api.demo() ? [...LINKS, { path: '/demo', icon: 'play', label: 'Demo' }] : LINKS));

  constructor() {
    this.api.loadDemo();

    effect(() => { if (this.api.loggedIn()) this.push.refresh(); });

    effect((onCleanup) => {
      if (!this.api.loggedIn()) { this.api.alerts.set([]); return; }
      this.api.loadAlerts();
      const sub = this.router.events.pipe(filter((e) => e instanceof NavigationEnd)).subscribe(() => this.api.loadAlerts());
      const timer = setInterval(() => this.api.loadAlerts(), 60_000);
      onCleanup(() => { sub.unsubscribe(); clearInterval(timer); });
    });
  }

  protected themeLabel() {
    return this.theme.current() === 'dark' ? 'Tema claro' : 'Tema oscuro';
  }
}
