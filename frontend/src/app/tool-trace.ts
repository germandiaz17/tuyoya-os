/**
 * Activity list of the tools used on an order: renders the `tool_call` events of its log.
 * Each row shows the server (Dropi MCP or TuyOS), tool name, summary, latency and, on failure,
 * the error text. Events are written by the backend (worker, sweep and assistant); this component
 * only reads them.
 */

import { Component, computed, input } from '@angular/core';
import { OrderEvent, ToolCallData } from './api';
import { ago, fullDate } from './ui';

@Component({
  selector: 'app-tool-trace',
  template: `
    @if (calls().length) {
      <ul class="trace card rows" aria-label="Actividad de herramientas">
        @for (c of calls(); track $index) {
          <li class="tr">
            <span class="srv pill sm" [class]="c.d.server === 'dropi' ? 't-blue' : 't-gray'">{{ c.d.server === 'dropi' ? 'Dropi MCP' : 'TuyOS' }}</span>
            <div class="body">
              <span class="mono tool">{{ c.d.tool }}</span>
              @if (c.d.summary) { <span class="sub sum">{{ c.d.summary }}</span> }
            </div>
            <span class="meta">
              <span class="dot" [class]="c.d.ok === false ? 't-red' : 't-green'" [title]="c.d.ok === false ? 'Con error' : 'Correcto'"></span>
              @if (c.d.ms != null) { <span class="mono sub xs">{{ c.d.ms }} ms</span> }
              <span class="sub xs" [title]="fullDate(c.at)">{{ ago(c.at) }}</span>
            </span>
            @if (c.d.ok === false && c.d.error) {
              <details class="errd"><summary>Ver error de Dropi</summary><pre class="mono">{{ c.d.error }}</pre></details>
            }
          </li>
        }
      </ul>
    }
  `,
  styles: [`
    :host { display: block; container-type: inline-size; }
    .trace { list-style: none; margin: 0; padding: 0; }
    .tr { display: grid; grid-template-columns: 82px minmax(0, 1fr) auto; gap: 4px 10px; align-items: start; padding: 8px 12px; }
    .srv { justify-content: flex-start; font-size: 11px; padding: 1px 8px 1px 7px; background: var(--tb); border-color: transparent; }
    .body { display: flex; flex-direction: column; gap: 1px; min-width: 0; }
    .tool { font-size: 12.5px; }
    .sum { overflow-wrap: anywhere; font-size: 12px; }
    .meta { display: flex; align-items: center; gap: 6px; padding-top: 3px; white-space: nowrap; }
    .errd { grid-column: 1 / -1; font-size: 12px; }
    .errd summary { cursor: pointer; color: var(--red); }
    .errd pre { margin: 4px 0 0; white-space: pre-wrap; overflow-wrap: anywhere; font-size: 12px; color: var(--red); }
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
  protected ago = ago;
  protected fullDate = fullDate;
  protected calls = computed(() => {
    const all = this.events().filter((e) => e.type === 'tool_call').map((e) => ({ d: e.data as unknown as ToolCallData, at: e.created_at })).reverse();
    return this.limit() > 0 ? all.slice(0, this.limit()) : all;
  });
}
