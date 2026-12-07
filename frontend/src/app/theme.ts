/** Light/dark theme service. The choice lives in localStorage ("tuyos-theme"). */

import { Injectable, signal } from '@angular/core';

export type ThemeName = 'light' | 'dark';

const KEY = 'tuyos-theme';
const META = { light: '#F5F6F8', dark: '#1D2129' };

/** Light/dark theme. index.html applies the saved one before Angular boots, so there is no flash. */
@Injectable({ providedIn: 'root' })
export class Theme {
  readonly current = signal<ThemeName>(this.initial());

  constructor() {
    this.apply(this.current());
  }

  toggle() {
    this.set(this.current() === 'dark' ? 'light' : 'dark');
  }

  set(name: ThemeName) {
    this.current.set(name);
    this.apply(name);
    try { localStorage.setItem(KEY, name); } catch { /* private mode */ }
  }

  private initial(): ThemeName {
    const fromDom = document.documentElement.dataset['theme'];
    if (fromDom === 'light' || fromDom === 'dark') return fromDom;
    return matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }

  private apply(name: ThemeName) {
    document.documentElement.dataset['theme'] = name;
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', META[name]);
  }
}
