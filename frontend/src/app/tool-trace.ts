/**
 * Timeline of the Dropi MCP / TuyOS tool calls of an order: renders its `tool_call` events and,
 * with `full`, also the `dropi_create_retry` and `dropi_create_failed` events that explain them.
 * Each row shows server, tool name, time, ok/error, the short summary and an expandable detail
 * (arguments, error, Dropi rejection detail, retry schedule). Events are written by the backend
 * (worker, risk assessment, sweep and assistant); this component only reads them.
 */

import { Component, computed, input } from '@angular/core';
import { OrderEvent, ToolCallData } from './api';
import { ago, fullDate } from './ui';

type Row = {
  kind: 'call' | 'retry' | 'failed';
  tool: string;
  server: string;
  ok: boolean;
  summary: string;
  ms: number | null;
  at: string;
  args: string | null;
  error: string | null;
  extra: [string, string][];
};

@Component({
  selector: 'app-tool-trace',
  template: `
    @if (calls().length) {
      <ol class="trace card rows" aria-label="Historial MCP">
        @for (c of calls(); track $index) {
          <li class="tr" [class.fail]="!c.ok">
            <span class="srv pill sm" [class]="c.server === 'dropi' ? 't-blue' : 't-gray'">{{ c.server === 'dropi' ? 'Dropi MCP' : 'TuyOS' }}</span>
            <div class="body">
              <span class="mono tool">{{ c.tool }}</span>
              @if (c.summary) { <span class="sub sum">{{ c.summary }}</span> }
            </div>
            <span class="meta">
              <span class="dot" [class]="c.ok ? 't-green' : 't-red'" [title]="c.ok ? 'Correcto' : 'Con error'"></span>
              <span class="st xs" [class.bad]="!c.ok">{{ c.ok ? 'OK' : 'Error' }}</span>
              @if (c.ms != null) { <span class="mono sub xs">{{ c.ms }} ms</span> }
              <span class="sub xs" [title]="fullDate(c.at)">{{ hhmm(c.at) }} · {{ ago(c.at) }}</span>
            </span>
            @if (c.args || c.error || c.extra.length) {
              <details class="det">
                <summary>{{ c.error ? 'Ver detalle del error' : 'Ver detalle' }}</summary>
                @for (x of c.extra; track x[0]) { <p class="kv"><span class="sub xs">{{ x[0] }}</span> <b class="mono">{{ x[1] }}</b></p> }
                @if (c.error) { <span class="sub xs">Respuesta de Dropi</span><pre class="mono err">{{ c.error }}</pre> }
                @if (c.args) { <span class="sub xs">Argumentos enviados</span><pre class="mono">{{ c.args }}</pre> }
              </details>
            }
          </li>
        }
      </ol>
    }
  `,
  styles: [`
    :host { display: block; container-type: inline-size; }
    .trace { list-style: none; margin: 0; padding: 0; }
    .tr { display: grid; grid-template-columns: 82px minmax(0, 1fr) auto; gap: 4px 10px; align-items: start; padding: 8px 12px; }
    .tr.fail { box-shadow: inset 3px 0 0 var(--red); }
    .srv { justify-content: flex-start; font-size: 11px; padding: 1px 8px 1px 7px; background: var(--tb); border-color: transparent; }
    .body { display: flex; flex-direction: column; gap: 1px; min-width: 0; }
    .tool { font-size: 12.5px; }
    .sum { overflow-wrap: anywhere; font-size: 12px; }
    .meta { display: flex; align-items: center; gap: 6px; padding-top: 3px; white-space: nowrap; }
    .st.bad { color: var(--red); font-weight: 600; }
    .det { grid-column: 1 / -1; font-size: 12px; }
    .det summary { cursor: pointer; color: var(--muted, inherit); }
    .tr.fail .det summary { color: var(--red); }
    .det pre { margin: 2px 0 6px; white-space: pre-wrap; overflow-wrap: anywhere; font-size: 12px; }
    .det pre.err { color: var(--red); }
    .kv { margin: 4px 0 0; display: flex; gap: 8px; flex-wrap: wrap; }
    @container (max-width: 440px) {
      .tr { grid-template-columns: minmax(0, 1fr) auto; }
      .srv { justify-self: start; }
      .body { grid-column: 1 / -1; grid-row: 2; }
    }
  `],
})
export class ToolTrace {
  events = input<OrderEvent[]>([]);
  limit = input<number>(0);
  /** Also show Dropi creation retries and failures (the order detail); the inbox only shows calls. */
  full = input<boolean>(false);
  protected ago = ago;
  protected fullDate = fullDate;

  protected hhmm(iso: string): string {
    const d = new Date(iso);
    return isNaN(d.getTime()) ? '' : d.toLocaleTimeString('es-CO', { hour: '2-digit', minute: '2-digit', hour12: false });
  }

  protected calls = computed(() => {
    const rows: Row[] = [];
    for (const e of this.events()) {
      const x = e.data as Record<string, any>;
      if (e.type === 'tool_call') {
        const d = e.data as unknown as ToolCallData;
        rows.push({
          kind: 'call', tool: d.tool, server: d.server, ok: d.ok !== false, summary: d.summary ?? '', ms: d.ms ?? null, at: e.created_at,
          args: d.args && Object.keys(d.args).length ? JSON.stringify(d.args, null, 2) : null,
          error: d.ok === false && d.error ? d.error : null, extra: [],
        });
      } else if (this.full() && e.type === 'dropi_create_retry') {
        rows.push({
          kind: 'retry', tool: 'create_order · reintento', server: 'dropi', ok: false, ms: null, at: e.created_at, args: null,
          summary: `Intento ${x['attempt']} de ${x['max']}; se reintenta a las ${this.hhmm(x['retry_after'])}`,
          error: x['error'] ?? null,
          extra: [['Intento', `${x['attempt']}/${x['max']}`], ['Reintento', x['retry_after'] ? fullDate(x['retry_after']) : '—']],
        });
      } else if (this.full() && e.type === 'dropi_create_failed') {
        rows.push({
          kind: 'failed', tool: 'create_order · rechazado', server: 'dropi', ok: false, ms: null, at: e.created_at, args: null,
          summary: x['kind'] === 'transient' ? 'Dropi no respondió' : x['kind'] === 'no_funds' ? 'Sin saldo en la wallet de Dropi' : 'Dropi no creó el pedido',
          error: x['detail'] || x['error'] || null,
          extra: [['Tipo', String(x['kind'] ?? '—')], ...(x['attempts'] ? [['Intentos', String(x['attempts'])] as [string, string]] : [])],
        });
      }
    }
    rows.reverse();
    return this.limit() > 0 ? rows.slice(0, this.limit()) : rows;
  });
}
