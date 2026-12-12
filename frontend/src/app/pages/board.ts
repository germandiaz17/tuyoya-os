/**
 * Task board ("Tablero"): the work of the agents in columns (to approve, to do, doing, done).
 * Reads and writes /api/board/tasks; the owner approves or rejects tasks that cost money or
 * publish something (gates: producto, creativos, presupuesto).
 */

import { NgTemplateOutlet } from '@angular/common';
import { Component, OnInit, computed, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { ActivatedRoute, Router } from '@angular/router';
import { Api, BoardTask } from '../api';
import { Icon } from '../icon';
import { Tone, ago, copy, fullDate, initials, properName } from '../ui';

export const TASK_LABEL: Record<string, string> = {
  review: 'Para aprobar', todo: 'Por hacer', doing: 'En curso', done: 'Hecho', rejected: 'Rechazado',
};
const TASK_TONE: Record<string, Tone> = { review: 'amber', todo: 'gray', doing: 'blue', done: 'green', rejected: 'red' };
const COLUMNS = ['review', 'todo', 'doing', 'done'];
const ALL_STATUSES = ['review', 'todo', 'doing', 'done', 'rejected'];
const GATE: Record<number, string> = { 1: 'producto', 2: 'creativos', 3: 'presupuesto' };
const EMPTY_FILTER: Record<string, string> = {
  review: 'Nada espera tu aprobación.', todo: 'No hay tareas por hacer.', doing: 'Ningún agente está trabajando en algo ahora.',
  done: 'Todavía no hay tareas terminadas.', rejected: 'No hay tareas rechazadas.',
};
const norm = (s: string) => s.normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();

@Component({
  selector: 'app-board',
  imports: [FormsModule, Icon, NgTemplateOutlet],
  styles: [`
    :host { display: block; }
    .workspace { min-height: 100vh; }
    .head { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
    .head .sub { font-size: 12.5px; }
    .toolbar .search { flex: 1 1 240px; }
    .lists { display: flex; flex-direction: column; gap: 6px; }
    .kanban { display: none; }
    .kcol { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
    .kcol-head { display: flex; align-items: center; gap: 8px; padding: 2px 4px; font-weight: 600; font-size: 13px; }
    .kcol-head .cnt { margin-left: auto; font: 500 12px 'Geist Mono', ui-monospace, monospace; color: var(--muted); }
    .kcol-body { display: flex; flex-direction: column; gap: 8px; padding: 8px; background: var(--card); border: 1px solid var(--line); border-radius: 10px; min-height: 120px; }
    .kcol.review .kcol-body { border-top: 2px solid var(--amber); }
    .kcol-scroll { overflow-y: auto; max-height: calc(100vh - 190px); }
    .kcol-scroll > * { flex-shrink: 0; }
    .kcol-empty { color: var(--muted); font-size: 12px; text-align: center; padding: 18px 6px; }
    .tcard {
      display: flex; flex-direction: column; align-items: stretch; justify-content: flex-start; gap: 6px; width: 100%; height: auto; min-height: 0;
      padding: 10px; text-align: left; white-space: normal; background: var(--raised); border: 1px solid transparent; border-radius: 8px; font-weight: 400;
    }
    .tcard:hover { background: var(--raised); border-color: var(--line-strong); }
    .tcard.sel { box-shadow: inset 3px 0 0 var(--accent); border-color: var(--line-strong); }
    .tcard .ttl { font-weight: 500; font-size: 13px; line-height: 1.35; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; }
    .tcard .meta { font-size: 12px; color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .tcard .gate { align-self: flex-start; font-size: 11.5px; padding: 1px 8px 1px 7px; }
    .tcard .foot { display: flex; align-items: center; gap: 6px; font-size: 11.5px; color: var(--muted); }
    .tcard .foot .avatar { width: 20px; height: 20px; border-radius: 6px; font-size: 9.5px; }
    .tcard .foot .who { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
    .workspace.open .tcard .foot .who { display: none; }
    .tcard .foot .when { margin-left: auto; white-space: nowrap; }
    .group { display: flex; flex-direction: column; gap: 6px; }
    .group .section-label { display: flex; align-items: center; gap: 8px; margin-top: 8px; }
    .group .section-label .cnt { font-family: 'Geist Mono', ui-monospace, monospace; }
    .gridlist { display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 8px; }
    .kcard-skel { display: flex; flex-direction: column; gap: 8px; padding: 10px; background: var(--raised); border-radius: 8px; }
    .panel-head h1 { font-size: 15px; flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .panel-body { flex: 1; min-height: 0; }
    .panel-body > * { flex-shrink: 0; }
    .panel .card { padding: 12px 14px; display: flex; flex-direction: column; gap: 10px; }
    .next-row p { overflow-wrap: anywhere; }
    .next-row .copy { display: flex; align-items: flex-start; }
    .next-row a { display: inline-flex; align-items: center; gap: 6px; overflow-wrap: anywhere; text-decoration: underline; }
    .desc { white-space: pre-wrap; overflow-wrap: anywhere; font-size: 13px; }
    .thread { display: flex; flex-direction: column; gap: 10px; }
    .cm { display: flex; gap: 10px; align-items: flex-start; }
    .cm .avatar { width: 26px; height: 26px; border-radius: 7px; font-size: 10.5px; }
    .cm .body { display: flex; flex-direction: column; gap: 2px; min-width: 0; flex: 1; }
    .cm .who { display: flex; gap: 8px; align-items: baseline; font-size: 12.5px; }
    .cm .who b { font-weight: 600; }
    .cm .who small { font-size: 11.5px; }
    .compose-box { display: flex; flex-direction: column; gap: 8px; align-items: stretch; }
    .compose-box textarea { resize: vertical; min-height: 72px; }
    .compose-box button { align-self: flex-end; }
    .flash { position: fixed; left: 50%; bottom: calc(var(--tabbar) + 16px); transform: translateX(-50%); z-index: 40; border: 1px solid var(--line); background: var(--card); color: var(--ink); padding: 6px 12px; border-radius: 8px; font-size: 12.5px; }
    @media (max-width: 639px) {
      .workspace-main { padding: 12px; }
      .next-row { grid-template-columns: 1fr; gap: 2px; }
      .toolbar .seg { width: 100%; }
      .toolbar .seg button { flex: 1 1 auto; }
    }
    @media (min-width: 1024px) {
      .flash { bottom: 24px; }
      .lists.hide-desk { display: none; }
      .kanban { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; align-items: start; }
    }
  `],
  template: `
    <main class="workspace" [class.open]="!!detail()">
      <div class="workspace-body">
        <section class="workspace-main" aria-label="Tablero de tareas">
          <div class="head">
            <h1>Tablero</h1>
            <span class="sub">Agentes de TuyoYa AI</span>
          </div>
          <div class="toolbar">
            <label class="search">
              <app-icon name="search" [size]="16" />
              <input type="search" placeholder="Buscar tarea, producto, agente" aria-label="Buscar tareas" [ngModel]="query()" (ngModelChange)="query.set($event)" />
            </label>
            <div class="seg" role="group" aria-label="Filtrar por estado">
              <button type="button" [class.on]="filter() === ''" (click)="filter.set('')">Todas <span class="n">{{ items().length }}</span></button>
              @for (s of statuses; track s) {
                <button type="button" [class.on]="filter() === s" (click)="filter.set(s)">{{ label(s) }} <span class="n">{{ total()[s] || 0 }}</span></button>
              }
            </div>
          </div>

          @if (detailFailed() !== null) {
            <div class="card empty-state" role="alert">
              <b>No se pudo abrir la tarea</b>
              <span>Revisa la conexión e inténtalo de nuevo.</span>
              <button type="button" class="btn sm primary" (click)="retryDetail()">Reintentar</button>
            </div>
          }
          @if (failed()) {
            <div class="card empty-state" role="alert">
              <app-icon name="board" [size]="20" />
              <b>No se pudo cargar el tablero</b>
              <span>Revisa la conexión e inténtalo de nuevo.</span>
              <button type="button" class="btn sm primary" (click)="load()">Reintentar</button>
            </div>
          } @else if (!loaded()) {
            <div class="kanban" aria-busy="true" aria-label="Cargando tareas">
              @for (c of columns; track c) {
                <div class="kcol">
                  <div class="kcol-head"><span class="dot t-{{ toneOf(c) }}"></span>{{ label(c) }}</div>
                  <div class="kcol-body">
                    @for (i of [1, 2, 3]; track i) {
                      <div class="kcard-skel"><span class="skel line"></span><span class="skel line" style="width:60%"></span><span class="skel line" style="width:40%"></span></div>
                    }
                  </div>
                </div>
              }
            </div>
            <div class="lists hide-desk" aria-busy="true" aria-label="Cargando tareas">
              @for (i of [1, 2, 3, 4, 5, 6]; track i) { <span class="skel row"></span> }
            </div>
          } @else if (!items().length) {
            <div class="card empty-state">
              <app-icon name="board" [size]="20" />
              <b>Sin tareas</b>
              <span>No hay tareas todavía. Los agentes las crean desde TuyOS.</span>
            </div>
          } @else if (!visible().length) {
            <div class="card empty-state">
              <app-icon name="board" [size]="20" />
              <b>{{ query().trim() ? 'Sin resultados' : 'Sin tareas aquí' }}</b>
              <span>{{ query().trim() ? 'Ninguna tarea coincide con “' + query().trim() + '”.' : emptyText() }}</span>
            </div>
          } @else {
            @if (!filter()) {
              <div class="kanban">
                @for (c of columns; track c) {
                  <section class="kcol" [class.review]="c === 'review'" [attr.aria-label]="label(c)">
                    <div class="kcol-head"><span class="dot t-{{ toneOf(c) }}"></span><h2>{{ label(c) }}</h2><span class="cnt">{{ byStatus(c).length }}</span></div>
                    <div class="kcol-body kcol-scroll">
                      @for (t of byStatus(c); track t.id) { <ng-container [ngTemplateOutlet]="card" [ngTemplateOutletContext]="{ $implicit: t }" /> }
                      @empty { <p class="kcol-empty">Sin tareas</p> }
                    </div>
                  </section>
                }
              </div>
            }
            <div class="lists" [class.hide-desk]="!filter()">
              @for (s of listStatuses(); track s) {
                @if (byStatus(s).length) {
                  <div class="group">
                    <h3 class="section-label"><span class="dot t-{{ toneOf(s) }}"></span>{{ label(s) }} <span class="cnt">{{ byStatus(s).length }}</span></h3>
                    <div class="gridlist">
                      @for (t of byStatus(s); track t.id) { <ng-container [ngTemplateOutlet]="card" [ngTemplateOutletContext]="{ $implicit: t }" /> }
                    </div>
                  </div>
                }
              }
            </div>
          }
        </section>

        @if (detail(); as d) {
          <aside class="panel" aria-label="Detalle de la tarea">
            <header class="panel-head">
              <button class="icon-btn only-desk" aria-label="Cerrar detalle" (click)="close()"><app-icon name="x" [size]="16" /></button>
              <button class="icon-btn only-mobile" aria-label="Volver al tablero" (click)="close()"><app-icon name="back" [size]="18" /></button>
              <h1>{{ d.title }}</h1>
              <span class="pill t-{{ toneOf(d.status) }}">{{ label(d.status) }}</span>
            </header>

            <div class="panel-body">
              @if (d.status === 'review') {
                <section class="next t-amber" aria-label="Siguiente paso">
                  <div class="next-row"><span>Qué pide</span><p>{{ d.gate_name || 'Aprobación' }}</p></div>
                  <div class="next-row">
                    <span>Entregable</span>
                    @if (!d.deliverable) { <p class="sub">Sin entregable</p> }
                    @else if (isUrl(d.deliverable)) {
                      <p><a [href]="d.deliverable" target="_blank" rel="noopener noreferrer">{{ d.deliverable }}<app-icon name="external" [size]="14" /></a></p>
                    } @else {
                      <span class="copy"><span class="mono" style="overflow-wrap:anywhere">{{ d.deliverable }}</span>
                        <button type="button" aria-label="Copiar ruta del entregable" (click)="cp(d.deliverable)"><app-icon name="copy" [size]="14" /></button>
                      </span>
                    }
                  </div>
                  <div class="next-foot">
                    <button class="primary" [disabled]="saving()" (click)="decide('done')"><app-icon name="check" [size]="16" />Aprobar</button>
                    <button class="danger" [disabled]="saving()" (click)="decide('rejected')">Rechazar</button>
                  </div>
                </section>
              }
              @if (msg()) { <p class="toast" [class.err]="err()" role="status">{{ msg() }}</p> }

              <section class="card" aria-label="Datos de la tarea">
                <div class="kv">
                  <div><span>Responsable</span><b>{{ d.assignee || '—' }}</b></div>
                  <div><span>Creada por</span><b>{{ d.created_by || '—' }}</b></div>
                  <div><span>Producto</span><b>{{ d.product || 'General' }}</b></div>
                  <div><span>Área</span><b>{{ d.department || '—' }}</b></div>
                  <div><span>Puerta</span><b>{{ d.gate ? gateText(d.gate) : 'Sin puerta' }}</b></div>
                  <div><span>Vence</span><b class="mono">{{ d.due_date || '—' }}</b></div>
                  <div class="wide"><span>Actualizada</span><b [title]="fullDate(d.updated_at)">{{ ago(d.updated_at) || '—' }}</b></div>
                </div>
              </section>

              @if (d.description) {
                <section>
                  <h3 class="section-label">Descripción</h3>
                  <p class="desc" style="margin-top:6px">{{ d.description }}</p>
                </section>
              }
              @if (d.deliverable && d.status !== 'review') {
                <section>
                  <h3 class="section-label">Entregable</h3>
                  @if (isUrl(d.deliverable)) {
                    <p style="margin-top:6px"><a [href]="d.deliverable" target="_blank" rel="noopener noreferrer" class="copy">{{ d.deliverable }}<app-icon name="external" [size]="14" /></a></p>
                  } @else {
                    <span class="copy" style="margin-top:6px"><span class="mono desc">{{ d.deliverable }}</span>
                      <button type="button" aria-label="Copiar ruta del entregable" (click)="cp(d.deliverable)"><app-icon name="copy" [size]="14" /></button>
                    </span>
                  }
                </section>
              }

              <section>
                <h3 class="section-label">Comentarios · {{ (d.comments || []).length }}</h3>
                <div class="thread" style="margin-top:10px">
                  @for (c of d.comments || []; track $index) {
                    <div class="cm">
                      <span class="avatar t-gray" aria-hidden="true">{{ initials(c.author) }}</span>
                      <div class="body">
                        <span class="who"><b>{{ author(c.author) }}</b><small [title]="fullDate(c.created_at)">{{ ago(c.created_at) }}</small></span>
                        <p class="desc">{{ c.body }}</p>
                      </div>
                    </div>
                  } @empty { <p class="sub xs">Sin comentarios.</p> }
                </div>
              </section>

              <div class="compose-box">
                <textarea id="task-comment" [(ngModel)]="comment" rows="3" aria-label="Comentario o instrucción para el agente" placeholder="Comentario o instrucción para el agente"></textarea>
                <button type="button" (click)="decide('')" [disabled]="saving() || !comment.trim()"><app-icon name="send" [size]="16" />Comentar</button>
              </div>
            </div>
          </aside>
        }
      </div>
    </main>
    @if (copied()) { <p class="flash" role="status">Copiado</p> }

    <ng-template #card let-t>
      <button type="button" class="tcard" [class.sel]="detail()?.id === t.id" (click)="open(t.id)">
        <span class="ttl">{{ t.title }}</span>
        <span class="meta">{{ t.product || 'General' }}@if (t.department) { · {{ t.department }} }</span>
        @if (t.gate > 0) { <span class="pill gate t-amber">{{ gateText(t.gate) }}</span> }
        <span class="foot">
          <span class="avatar t-{{ toneOf(t.status) }}" aria-hidden="true">{{ initials(t.assignee || t.created_by) }}</span>
          <span class="who">{{ t.assignee || t.created_by || 'Sin responsable' }}</span>
          <span class="when">{{ ago(t.updated_at) }}</span>
        </span>
      </button>
    </ng-template>
  `,
})
export class Board implements OnInit {
  private api = inject(Api);
  private route = inject(ActivatedRoute);
  private router = inject(Router);
  protected initials = initials;
  protected ago = ago;
  protected fullDate = fullDate;
  protected properName = properName;
  protected columns = COLUMNS;
  protected statuses = ALL_STATUSES;
  protected items = signal<BoardTask[]>([]);
  protected loaded = signal(false);
  protected failed = signal(false);
  protected detailFailed = signal<number | null>(null);
  protected detail = signal<BoardTask | null>(null);
  protected msg = signal('');
  protected err = signal(false);
  protected saving = signal(false);
  protected copied = signal(false);
  protected filter = signal('');
  protected query = signal('');
  protected comment = '';

  protected total = computed(() => {
    const out: Record<string, number> = {};
    for (const t of this.items()) out[t.status] = (out[t.status] ?? 0) + 1;
    return out;
  });
  protected visible = computed(() => {
    const f = this.filter();
    const q = norm(this.query().trim());
    return this.items().filter((t) =>
      (!f || t.status === f)
      && (!q || [t.title, t.product, t.assignee, t.department].some((v) => norm(v ?? '').includes(q))));
  });
  protected listStatuses = computed(() => (this.filter() ? [this.filter()] : ALL_STATUSES));
  protected emptyText = computed(() => EMPTY_FILTER[this.filter()] ?? 'No hay tareas todavía.');

  ngOnInit() {
    this.load();
    this.route.queryParamMap.subscribe((q) => {
      const id = Number(q.get('id'));
      if (id) this.fetch(id);
      else this.detail.set(null);
    });
  }

  author(n: string) { return /[A-ZÁÉÍÓÚ]/.test(n) ? n : properName(n); }
  label(s: string) { return TASK_LABEL[s] ?? s; }
  toneOf(s: string) { return TASK_TONE[s] ?? 'gray'; }
  byStatus(s: string) { return this.visible().filter((t) => t.status === s); }
  isUrl(v: string) { return /^https?:\/\//i.test(v.trim()); }
  gateText(g: number) { return `Puerta ${g} · ${GATE[g] ?? ''}`.trim(); }

  load() {
    this.failed.set(false);
    this.api.board().subscribe({
      next: (b) => { this.items.set(b.items); this.loaded.set(true); },
      error: () => this.failed.set(true),
    });
  }

  async cp(text: string) {
    if (await copy(text)) { this.copied.set(true); setTimeout(() => this.copied.set(false), 1500); }
  }

  open(id: number) { this.router.navigate([], { queryParams: { id } }); }
  close() { this.router.navigate([], { queryParams: {} }); }
  private fetch(id: number) {
    this.msg.set('');
    this.detailFailed.set(null);
    this.api.task(id).subscribe({
      next: (t) => { this.detail.set(t); window.scrollTo({ top: 0 }); },
      error: () => this.detailFailed.set(id),
    });
  }
  retryDetail() {
    const id = this.detailFailed();
    if (id !== null) this.fetch(id);
  }

  decide(status: string) {
    const d = this.detail();
    if (!d) return;
    if (status === 'rejected' && !this.comment.trim()) {
      this.err.set(true); this.msg.set('Escribe qué hay que cambiar antes de rechazar');
      document.getElementById('task-comment')?.focus();
      return;
    }
    const body: { status?: string; comment: string; assignee?: string } = { comment: this.comment };
    if (status) body.status = status;
    if (status === 'rejected') body.assignee = d.created_by;
    this.saving.set(true);
    this.api.patchTask(d.id, body).subscribe({
      next: (t) => { this.saving.set(false); this.detail.set(t); this.comment = ''; this.err.set(false); this.msg.set('Listo'); this.load(); },
      error: (e) => { this.saving.set(false); this.err.set(true); this.msg.set(e.error?.detail ?? 'No se pudo'); },
    });
  }
}
