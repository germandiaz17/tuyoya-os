/**
 * Command palette (Ctrl/Cmd+K or "/"): search orders, chats and pages from one box.
 * Orders and conversations are fetched once and cached for 30 s; matching is accent-insensitive
 * and also finds phones with or without the +57 prefix.
 */

import { Component, ElementRef, HostListener, Injectable, computed, effect, inject, signal, viewChild } from '@angular/core';
import { Router } from '@angular/router';
import { Api, Conversation, Order } from './api';
import { Icon } from './icon';
import { Theme } from './theme';
import { TrafficDot } from './traffic';
import { money, phone, properName, statusLabel, tone } from './ui';

const TTL = 30_000;

@Injectable({ providedIn: 'root' })
export class Palette {
  private api = inject(Api);
  readonly isOpen = signal(false);
  readonly query = signal('');
  readonly orders = signal<Order[]>([]);
  readonly chats = signal<Conversation[]>([]);
  private loadedAt = 0;

  open() {
    this.query.set('');
    this.isOpen.set(true);
    this.load();
  }
  close() { this.isOpen.set(false); }
  toggle() { this.isOpen() ? this.close() : this.open(); }

  private load() {
    if (Date.now() - this.loadedAt < TTL) return;
    this.loadedAt = Date.now();
    this.api.orders().subscribe({ next: (o) => this.orders.set(o), error: () => (this.loadedAt = 0) });
    this.api.conversations().subscribe({ next: (c) => this.chats.set(c), error: () => (this.loadedAt = 0) });
  }
}

type Item =
  | { id: string; kind: 'order'; order: Order }
  | { id: string; kind: 'chat'; chat: Conversation }
  | { id: string; kind: 'nav'; label: string; icon: string; path: string }
  | { id: string; kind: 'theme'; label: string; icon: string };
interface Group { title: string; items: Item[]; }

const norm = (s: string | null | undefined) => (s ?? '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();
const digits = (s: string | null | undefined) => (s ?? '').replace(/\D/g, '');
const stripCountry = (d: string) => (d.length > 10 && d.startsWith('57') ? d.slice(2) : d);

@Component({
  selector: 'app-palette',
  imports: [Icon, TrafficDot],
  template: `
    @if (palette.isOpen()) {
      <div class="palette-backdrop" (mousedown)="onBackdrop($event)">
        <div class="palette" role="dialog" aria-modal="true" aria-label="Buscar">
          <div class="palette-input">
            <app-icon name="search" [size]="17" />
            <input #field type="text" autocomplete="off" spellcheck="false" placeholder="Buscar pedido, cliente, guía o ir a…"
                   aria-label="Buscar" role="combobox" aria-expanded="true" aria-controls="palette-list" aria-autocomplete="list"
                   [attr.aria-activedescendant]="activeItem() ? 'pal-' + activeItem()!.id : null"
                   [value]="palette.query()" (input)="onInput($event)" (keydown)="onKey($event)" />
            <span class="kbd">Esc</span>
          </div>
          <div class="palette-list" id="palette-list" role="listbox" aria-label="Resultados" #list>
            @for (g of groups(); track g.title) {
              <div class="palette-group" role="presentation">{{ g.title }}</div>
              @for (it of g.items; track it.id) {
                <button type="button" role="option" tabindex="-1" class="palette-item" [id]="'pal-' + it.id"
                        [class.active]="it.id === activeId()" [attr.aria-selected]="it.id === activeId()"
                        (mousemove)="activeId.set(it.id)" (mousedown)="$event.preventDefault()" (click)="select(it)">
                  @switch (it.kind) {
                    @case ('order') {
                      <span class="pill t-{{ tone(it.order.status) }}">{{ statusLabel(it.order.status) }}</span>
                      <app-traffic [level]="it.order.traffic" [reason]="it.order.traffic_reason" [label]="false" />
                      <span class="mono ref">{{ it.order.shopify_name }}</span>
                      <span class="grow clamp"><span class="title clamp">{{ properName(it.order.customer_name) }}</span></span>
                      <span class="sub clamp city">{{ it.order.city }}</span>
                      <span class="mono total">{{ money(it.order.total) }}</span>
                    }
                    @case ('chat') {
                      <span class="ico"><app-icon name="chat" [size]="16" /></span>
                      <span class="grow">
                        <span class="title clamp">{{ it.chat.customer_name ? properName(it.chat.customer_name) : phone(it.chat.phone) }}</span>
                        <span class="sub clamp">{{ it.chat.last_message }}</span>
                      </span>
                      @if (it.chat.unread) { <span class="unread" [attr.aria-label]="it.chat.unread + ' sin leer'">{{ it.chat.unread }}</span> }
                    }
                    @default {
                      <span class="ico"><app-icon [name]="$any(it).icon" [size]="16" /></span>
                      <span class="grow"><span class="title">{{ $any(it).label }}</span></span>
                    }
                  }
                </button>
              }
            } @empty {
              <p class="palette-empty sub">Nada coincide con “{{ palette.query().trim() }}”</p>
            }
          </div>
          <div class="palette-foot"><span>↑↓ moverse · Enter abrir · Esc cerrar</span></div>
        </div>
      </div>
    }
  `,
  styles: [`
    .palette-item .ico { color: var(--muted); display: inline-flex; width: 18px; justify-content: center; flex-shrink: 0; }
    .palette-item .grow { min-width: 0; }
    .palette-item .clamp { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .palette-item .ref { color: var(--muted); font-size: 12px; flex-shrink: 0; }
    .palette-item .city { flex: 0 1 140px; text-align: right; }
    .palette-item .total { flex: 0 0 82px; text-align: right; font-size: 12.5px; }
    .palette-item .pill { min-width: 104px; }
    .palette-empty { padding: 28px 16px; text-align: center; }
    .palette-input input { flex: 1; min-width: 0; }
    @media (max-width: 640px) {
      .palette-item .city, .palette-item .pill { display: none; }
      .palette-item .total { flex-basis: auto; }
    }
  `],
})
export class PaletteComponent {
  protected palette = inject(Palette);
  private router = inject(Router);
  private theme = inject(Theme);
  private field = viewChild<ElementRef<HTMLInputElement>>('field');
  private list = viewChild<ElementRef<HTMLElement>>('list');

  protected tone = tone;
  protected statusLabel = statusLabel;
  protected properName = properName;
  protected money = money;
  protected phone = phone;
  protected activeId = signal('');

  private navItems = computed<Item[]>(() => [
    { id: 'nav-hoy', kind: 'nav', label: 'Hoy', icon: 'home', path: '/resumen' },
    { id: 'nav-pedidos', kind: 'nav', label: 'Pedidos', icon: 'box', path: '/pedidos' },
    { id: 'nav-chats', kind: 'nav', label: 'Chats', icon: 'chat', path: '/chats' },
    { id: 'nav-tablero', kind: 'nav', label: 'Tablero', icon: 'board', path: '/tablero' },
    { id: 'nav-integraciones', kind: 'nav', label: 'Integraciones', icon: 'plug', path: '/integraciones' },
    { id: 'theme', kind: 'theme', icon: this.theme.current() === 'dark' ? 'sun' : 'moon', label: this.theme.current() === 'dark' ? 'Cambiar a tema claro' : 'Cambiar a tema oscuro' },
  ]);

  protected groups = computed<Group[]>(() => {
    const q = norm(this.palette.query()).trim();
    const nav = this.navItems();
    if (!q) {
      const decide = this.palette.orders().filter((o) => ['needs_info', 'incident', 'exception', 'returning'].includes(o.status) && !o.is_test).slice(0, 5);
      const out: Group[] = [];
      if (decide.length) out.push({ title: 'Requieren tu decisión', items: decide.map((o) => ({ id: 'o' + o.id, kind: 'order', order: o })) });
      out.push({ title: 'Ir a', items: nav });
      return out;
    }
    const numeric = /^[\d\s+#-]+$/.test(q);
    const qDigits = stripCountry(digits(q));
    const tokens = q.split(/\s+/).map((t) => t.replace(/^#/, '')).filter(Boolean);
    const orders = this.palette.orders().filter((o) => {
      const phoneD = digits(o.phone);
      if (numeric && qDigits) return norm(o.shopify_name).replace('#', '').includes(qDigits) || phoneD.includes(qDigits) || norm(o.tracking_code).includes(qDigits);
      const hay = [norm(o.shopify_name).replace('#', ''), norm(o.customer_name), norm(o.city), norm(o.tracking_code), norm(o.department)].join(' ');
      return tokens.every((t) => hay.includes(t));
    }).slice(0, 8);
    const chats = this.palette.chats().filter((c) => {
      const phoneD = digits(c.phone);
      if (numeric && qDigits) return phoneD.includes(qDigits) || norm(c.order_name).replace('#', '').includes(qDigits);
      const hay = [norm(c.customer_name), norm(c.order_name).replace('#', '')].join(' ');
      return tokens.every((t) => hay.includes(t));
    }).slice(0, 5);
    const navs = nav.filter((n) => norm((n as { label: string }).label).includes(q));
    const out: Group[] = [];
    if (orders.length) out.push({ title: 'Pedidos', items: orders.map((o) => ({ id: 'o' + o.id, kind: 'order', order: o })) });
    if (chats.length) out.push({ title: 'Chats', items: chats.map((c) => ({ id: 'c' + c.phone, kind: 'chat', chat: c })) });
    if (navs.length) out.push({ title: 'Ir a', items: navs });
    return out;
  });

  private flat = computed(() => this.groups().flatMap((g) => g.items));
  protected activeItem = computed(() => this.flat().find((i) => i.id === this.activeId()) ?? null);

  constructor() {
    effect(() => {
      if (!this.palette.isOpen()) return;
      const f = this.field();
      if (f) f.nativeElement.focus();
    });
    // Keep the active item valid whenever the results change.
    effect(() => {
      const flat = this.flat();
      if (!flat.some((i) => i.id === this.activeId())) this.activeId.set(flat[0]?.id ?? '');
    });
  }

  @HostListener('document:keydown', ['$event'])
  onGlobalKey(e: KeyboardEvent) {
    if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      this.palette.toggle();
      return;
    }
    if (e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey && !this.palette.isOpen()) {
      const t = e.target as HTMLElement | null;
      if (t && (['INPUT', 'TEXTAREA', 'SELECT'].includes(t.tagName) || t.isContentEditable)) return;
      e.preventDefault();
      this.palette.open();
    }
  }

  protected onInput(e: Event) {
    this.palette.query.set((e.target as HTMLInputElement).value);
    this.activeId.set('');
  }

  protected onBackdrop(e: MouseEvent) {
    if (e.target === e.currentTarget) this.palette.close();
  }

  protected onKey(e: KeyboardEvent) {
    const flat = this.flat();
    const i = flat.findIndex((x) => x.id === this.activeId());
    switch (e.key) {
      case 'ArrowDown': e.preventDefault(); this.move(flat, i < 0 ? 0 : (i + 1) % flat.length); break;
      case 'ArrowUp': e.preventDefault(); this.move(flat, i < 0 ? flat.length - 1 : (i - 1 + flat.length) % flat.length); break;
      case 'Enter': { e.preventDefault(); const it = flat[i]; if (it) this.select(it); break; }
      case 'Escape': e.preventDefault(); this.palette.close(); break;
      case 'Tab': e.preventDefault(); break;
    }
  }

  private move(flat: Item[], idx: number) {
    const it = flat[idx];
    if (!it) return;
    this.activeId.set(it.id);
    setTimeout(() => this.list()?.nativeElement.querySelector(`[id="pal-${it.id}"]`)?.scrollIntoView({ block: 'nearest' }));
  }

  protected select(it: Item) {
    this.palette.close();
    switch (it.kind) {
      case 'order': this.router.navigate(['/pedidos'], { queryParams: { id: it.order.id } }); break;
      case 'chat': this.router.navigate(['/chats', it.chat.phone.replace('+', '')]); break;
      case 'nav': this.router.navigateByUrl(it.path); break;
      case 'theme': this.theme.toggle(); break;
    }
  }
}
