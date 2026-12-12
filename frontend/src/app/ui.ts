/**
 * Presentation helpers shared by the pages: status labels and tones, groups for the Hoy page,
 * money/phone/date formatting, and `nextStep`, which turns an order into the one thing the
 * owner should do next. Pure functions, no HTTP.
 */

import type { Order, OrderEvent } from './api';

export type Tone = 'red' | 'amber' | 'blue' | 'green' | 'gray';

/** One catalog for every order status: the same name and color on every screen. */
export const STATUS: Record<string, { label: string; tone: Tone }> = {
  received: { label: 'Recibido', tone: 'amber' },
  validated: { label: 'Validado', tone: 'amber' },
  needs_info: { label: 'Faltan datos', tone: 'red' },
  awaiting_confirmation: { label: 'Por confirmar', tone: 'amber' },
  confirmed: { label: 'Confirmado', tone: 'blue' },
  awaiting_guide: { label: 'Esperando guía', tone: 'blue' },
  dispatched: { label: 'Despachado', tone: 'blue' },
  in_transit: { label: 'En camino', tone: 'blue' },
  at_office: { label: 'En oficina', tone: 'blue' },
  incident: { label: 'Novedad', tone: 'red' },
  exception: { label: 'Revisar', tone: 'red' },
  delivered: { label: 'Entregado', tone: 'green' },
  returning: { label: 'En devolución', tone: 'red' },
  returned: { label: 'Devuelto', tone: 'red' },
  cancelled: { label: 'Cancelado', tone: 'gray' },
  test: { label: 'Prueba', tone: 'gray' },
};
export const STATUS_LABEL: Record<string, string> = Object.fromEntries(Object.entries(STATUS).map(([k, v]) => [k, v.label]));

export const tone = (status: string | null | undefined): Tone => STATUS[status ?? '']?.tone ?? 'gray';
export const statusLabel = (status: string | null | undefined) => STATUS[status ?? '']?.label ?? status ?? '—';

export interface Group { key: string; title: string; tone: Tone; statuses: string[]; }

export const GROUPS: Group[] = [
  { key: 'decide', title: 'Decides tú', tone: 'red', statuses: ['exception', 'needs_info', 'incident', 'returning'] },
  { key: 'waiting', title: 'Por confirmar', tone: 'amber', statuses: ['received', 'validated', 'awaiting_confirmation'] },
  { key: 'way', title: 'En camino', tone: 'blue', statuses: ['confirmed', 'awaiting_guide', 'dispatched', 'in_transit', 'at_office'] },
  { key: 'closed', title: 'Cerrados', tone: 'green', statuses: ['delivered', 'returned', 'cancelled'] },
];

/** Short muted line describing the autonomous novelty action, or ''. */
export function noveltyLine(o: { status: string; novelty_action?: { action: string; hint: string } | null }): string {
  const na = o.status === 'incident' ? o.novelty_action : null;
  if (!na) return '';
  const t: Record<string, string> = { esperar: 'Esperando cliente', reofrecer: 'Reofrecer', devolver: 'Devolver', caso_cas: 'Caso CAS', revisar: 'Revisar' };
  return `Acción: ${t[na.action] ?? na.action}`;
}

/** Raw Dropi status to show under the chip, or '' when it adds nothing over the label. */
export function dropiNote(o: { status: string; dropi_status?: string | null }): string {
  const raw = (o.dropi_status ?? '').trim();
  if (!raw) return '';
  const fold = (t: string) => t.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase().replace(/[_\s]+/g, ' ').trim();
  return fold(raw) === fold(statusLabel(o.status)) ? '' : raw;
}

export const groupOf = (key: string) => GROUPS.find((g) => g.key === key);

/** Shipping progress, 0–4, for the four-segment bar. */
const STEP: Record<string, number> = { confirmed: 1, awaiting_guide: 1, returning: 0, dispatched: 2, in_transit: 3, incident: 3, at_office: 4, delivered: 4 };
export const step = (status: string) => STEP[status] ?? 0;

export function initials(name?: string | null): string {
  const parts = (name ?? '').trim().split(/\s+/).filter(Boolean);
  return ((parts[0]?.[0] ?? '?') + (parts[1]?.[0] ?? '')).toUpperCase();
}

export const firstName = (name?: string | null) => (name ?? '').trim().split(/\s+/)[0] || 'Cliente';

/** "juan  DAVID garzon" → "Juan David Garzon". */
export const properName = (name?: string | null) =>
  (name ?? '').trim().toLowerCase().replace(/\s+/g, ' ').replace(/(^|\s)\p{L}/gu, (c) => c.toUpperCase());

/** "Crema Candela 300 ml – Cuidado para piel…" → "Crema Candela 300 ml". */
export const productName = (title?: string | null) => (title ?? '').split(/\s+[–—-]\s+/)[0].trim() || 'Sin producto';

/** Distinct product names of an order, joined: "Crema Candela 300 ml" or "Polo piqué + Crema Candela". */
export function productLabel(o: { products?: { title: string }[] }): string {
  const names = [...new Set((o.products ?? []).map((p) => productName(p.title)))];
  return names.length ? names.join(' + ') : '—';
}

export const money = (v: string | number) => '$' + Math.round(+v).toLocaleString('es-CO');

/** +573000000301 → "+57 300 000 0301". */
export function phone(v?: string | null): string {
  if (!v) return '—';
  const d = v.replace(/\D/g, '');
  const local = d.length === 12 && d.startsWith('57') ? d.slice(2) : d.length === 10 ? d : '';
  return local ? `+57 ${local.slice(0, 3)} ${local.slice(3, 6)} ${local.slice(6)}` : v;
}

/** Tracking codes in groups of four so they can be read aloud. */
export const guide = (v?: string | null) => (v ? v.replace(/(.{4})(?=.)/g, '$1 ') : '—');

export function ago(iso?: string | null): string {
  if (!iso) return '';
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return 'ahora';
  if (s < 3600) return `hace ${Math.floor(s / 60)} min`;
  if (s < 86400) return `hace ${Math.floor(s / 3600)} h`;
  const d = Math.floor(s / 86400);
  return d === 1 ? 'ayer' : `hace ${d} d`;
}

export const fullDate = (iso?: string | null) =>
  iso ? new Date(iso).toLocaleString('es-CO', { weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '';

export function today(): string {
  const s = new Intl.DateTimeFormat('es-CO', { weekday: 'long', day: 'numeric', month: 'long' }).format(new Date());
  return s.charAt(0).toUpperCase() + s.slice(1);
}

export async function copy(text: string): Promise<boolean> {
  try { await navigator.clipboard.writeText(text); return true; } catch { return false; }
}

/** What TuyOS suggests doing next with an order. `action` is what the main button does. */
export const DROPI_NOVELTIES_URL = 'https://app.dropi.co/dashboard/novelties';
export const DROPI_ORDERS_URL = 'https://app.dropi.co/dashboard/orders';
export const needsDropiConfirm = (reason?: string | null) => (reason ?? '').trim().startsWith('Confirmar en Dropi');

export interface NextStep {
  what: string;
  suggest: string;
  cta: string;
  action: 'notice' | 'confirm' | 'edit' | 'chat' | 'external' | 'copy' | 'none';
  copyText?: string;
  template?: string;
  href?: string;
  tone: Tone;
}

/**
 * The single next thing the owner should do for an order: what happened, a suggestion and a
 * call to action (open chat, send a notice, copy CAS text, open Dropi, or nothing).
 * Decided from the status, status_reason and the event log; `action: 'none'` means TuyOS handles it.
 */
export function nextStep(o: Order, events: OrderEvent[] = []): NextStep {
  const reason = (o.status_reason ?? '').trim();
  const lastCustomer = [...events].reverse().find((e) => e.type === 'customer_message');
  const said = lastCustomer ? String((lastCustomer.data as Record<string, unknown>)['text'] ?? '') : '';
  const lastDropi = [...events].reverse().find((e) => e.type === 'dropi_status');
  const novelty = lastDropi ? String((lastDropi.data as Record<string, unknown>)['novedad'] ?? '') : '';
  switch (o.status) {
    case 'needs_info':
      return { what: reason || 'Al pedido le faltan datos para despacharlo.', suggest: 'Completar los datos con lo que diga el cliente y revalidar. TuyOS ya se los pidió por WhatsApp.', cta: 'Completar datos', action: 'edit', tone: 'red' };
    case 'exception':
      return { what: reason || 'Una regla detuvo el pedido.', suggest: 'Revisar el motivo y decidir si se confirma o se cancela.', cta: 'Marcar confirmado', action: 'confirm', tone: 'red' };
    case 'incident': {
      const na = o.novelty_action;
      if (na) {
        const titles: Record<string, string> = {
          esperar: 'Esperando respuesta del cliente', reofrecer: 'Cliente listo: reofrecer en Dropi',
          devolver: 'Cliente rechaza: devolver en Dropi', caso_cas: 'Abrir caso CAS con la transportadora', revisar: 'Revisar novedad',
        };
        const title = titles[na.action] ?? 'Revisar novedad';
        const parts = [novelty || reason, na.customer_said ? `El cliente dijo: “${na.customer_said}”.` : '', na.hint].filter(Boolean);
        const what = `${title}. ${parts.join(' ')}`.trim();
        const suggest = na.action === 'caso_cas' ? 'Copia el texto y ábrelo como caso CAS con la transportadora.'
          : na.action === 'esperar' ? 'Todavía no hay acción en Dropi; espera la respuesta o reenvía el aviso.'
          : 'Resuélvelo en Dropi, sección Novedades → Solucionar.';
        if (na.action === 'caso_cas' && na.cas_text) {
          return { what, suggest, cta: 'Copiar texto para CAS', action: 'copy', copyText: na.cas_text, tone: 'red' };
        }
        return { what, suggest, cta: 'Abrir novedades en Dropi', action: 'external', href: DROPI_NOVELTIES_URL, tone: 'red' };
      }
      return {
        what: novelty || reason || 'La transportadora reportó una novedad.',
        suggest: said ? `El cliente respondió: “${said}”. Pedir que reofrezcan el pedido.` : 'Avisar al cliente, pedirle un horario y luego pedir que reofrezcan.',
        cta: said ? 'Abrir chat' : 'Avisar al cliente', action: said ? 'chat' : 'notice', template: 'novedad_entrega', tone: 'red',
      };
    }
    case 'at_office':
      return { what: reason || 'El pedido está en la oficina de la transportadora.', suggest: 'Recordarle al cliente que lo recoja antes de que lo devuelvan.', cta: 'Enviar recordatorio', action: 'notice', template: 'pedido_en_oficina', tone: 'blue' };
    case 'received': case 'validated': case 'awaiting_confirmation':
      return { what: 'Esperando que el cliente confirme por WhatsApp.', suggest: 'TuyOS envía recordatorios a las 12 h y 24 h. Si confirmó por otro medio, márcalo.', cta: 'Marcar confirmado', action: 'confirm', tone: 'amber' };
    case 'awaiting_guide':
      return { what: `Confirmado en Dropi (${o.dropi_order_id ?? '—'}). Falta que generen la guía.`, suggest: 'Nada que hacer: TuyOS revisa Dropi cada 15 minutos y le avisa al cliente cuando salga.', cta: '', action: 'none', tone: 'blue' };
    case 'returning':
      return { what: 'La transportadora está devolviendo el pedido.' + (o.dropi_status ? ` (${o.dropi_status})` : ''), suggest: 'Si el cliente aún lo quiere, abre un caso en Dropi (CAS) para frenar la devolución.', cta: 'Abrir en Dropi', action: 'external', href: DROPI_ORDERS_URL, tone: 'red' };
    case 'confirmed':
      if (reason.startsWith('Confirmar en Dropi')) {
        return { what: 'Shopify ya lo subió a Dropi pero está en PENDIENTE CONFIRMACION.', suggest: 'Confírmalo en Dropi para que se despache. El MCP de Dropi aún no permite confirmarlo desde TuyOS.', cta: 'Abrir en Dropi', action: 'external', href: DROPI_ORDERS_URL, tone: 'amber' };
      }
      return { what: o.dropi_order_id ? `Creado en Dropi (${o.dropi_order_id}). Esperando confirmación de Dropi.` : 'Confirmado, pendiente de crear en Dropi.', suggest: 'No hay nada que hacer: TuyOS avisa al cliente cuando salga despachado.', cta: '', action: 'none', tone: 'blue' };
    case 'dispatched': case 'in_transit':
      return { what: 'En manos de la transportadora.', suggest: 'TuyOS revisa Dropi cada 15 minutos y avisa si hay novedad.', cta: '', action: 'none', tone: 'blue' };
    default:
      return { what: reason || statusLabel(o.status), suggest: 'Pedido cerrado.', cta: '', action: 'none', tone: tone(o.status) };
  }
}

/** Stock thermometer: level -> tone (ok green, watch yellow, risk orange~amber, critical red, out/unknown gray). */
export const STOCK_TONE: Record<string, string> = { ok: 'green', watch: 'amber', risk: 'orange', critical: 'red', out: 'gray', unknown: 'gray' };
export const stockTone = (level: string | null | undefined): string => STOCK_TONE[level ?? ''] ?? 'gray';
/** "≈ 12 días" for a days-of-coverage number; "Sin datos" when unknown. */
export function daysText(d: number | null | undefined): string {
  if (d == null) return 'Sin datos';
  if (d >= 100) return '≈ 99+ días';
  const n = d < 10 ? Math.round(d * 10) / 10 : Math.round(d);
  return `≈ ${n.toLocaleString('es-CO')} ${n === 1 ? 'día' : 'días'}`;
}

/** "se agota aprox. el vie 11 dic" from a YYYY-MM-DD date (Bogotá); '' when unknown. */
export function runsOutText(date: string | null | undefined, out = false): string {
  if (out) return 'Agotado hoy';
  if (!date) return '';
  const [y, m, d] = date.split('-').map(Number);
  const day = new Date(y, m - 1, d);
  const txt = day.toLocaleDateString('es-CO', { weekday: 'short', day: 'numeric', month: 'short' }).replace(/\./g, '').replace(',', '');
  return `se agota aprox. el ${txt}`;
}

/** Today as YYYY-MM-DD in Bogotá (the calendar the backend uses for periods). */
export function bogotaToday(): string {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'America/Bogota', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date());
}

/** Adds `n` calendar days to a YYYY-MM-DD string (pure calendar math, no timezone involved). */
export function shiftDay(iso: string, n: number): string {
  const [y, m, d] = iso.split('-').map(Number);
  return new Date(Date.UTC(y, m - 1, d + n)).toISOString().slice(0, 10);
}
