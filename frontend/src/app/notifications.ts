/**
 * Web Push in the browser: registers /sw.js, asks permission, subscribes with the backend's
 * VAPID key (GET /api/push/key) and sends the subscription to POST /api/push/subscribe.
 * The service worker only shows pushes; there is no offline cache.
 */

import { Injectable, inject, signal } from '@angular/core';
import { firstValueFrom } from 'rxjs';
import { Api } from './api';

function keyBytes(base64Url: string): Uint8Array<ArrayBuffer> {
  const pad = '='.repeat((4 - (base64Url.length % 4)) % 4);
  const raw = atob((base64Url + pad).replace(/-/g, '+').replace(/_/g, '/'));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
}

/** Phone notifications through Web Push. Needs HTTPS and, on iPhone, the app added to the home screen. */
@Injectable({ providedIn: 'root' })
export class Notifications {
  private api = inject(Api);
  readonly supported = 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
  readonly state = signal<'unknown' | 'on' | 'off' | 'blocked'>('unknown');
  readonly error = signal('');

  async refresh() {
    if (!this.supported) return;
    if (Notification.permission === 'denied') return this.state.set('blocked');
    const reg = await navigator.serviceWorker.register('/sw.js');
    this.state.set((await reg.pushManager.getSubscription()) ? 'on' : 'off');
  }

  /** Asks permission, subscribes this browser and registers it with the backend. 503 = no VAPID keys. */
  async enable() {
    this.error.set('');
    try {
      const reg = await navigator.serviceWorker.register('/sw.js');
      if ((await Notification.requestPermission()) !== 'granted') return this.state.set('blocked');
      const { key } = await firstValueFrom(this.api.pushKey());
      const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(key) });
      await firstValueFrom(this.api.pushSubscribe(sub.toJSON()));
      this.state.set('on');
    } catch (e: any) {
      this.error.set(e?.status === 503 ? 'Faltan las claves VAPID en el .env' : 'No se pudieron activar los avisos');
    }
  }

  async test() {
    const r = await firstValueFrom(this.api.pushTest());
    this.error.set(r.delivered ? '' : 'No se entregó ningún aviso');
  }
}
