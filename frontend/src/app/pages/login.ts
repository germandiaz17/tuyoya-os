/** Login page: posts the admin password to /api/auth/login and stores the bearer token. */

import { Component, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { Router } from '@angular/router';
import { Api } from '../api';
import { Logo } from '../logo';

@Component({
  selector: 'app-login',
  imports: [FormsModule, Logo],
  template: `
    <form class="card login" (ngSubmit)="go()">
      <div class="brand">
        <app-logo [size]="32" />
        <span>TuyOS</span>
      </div>
      <p class="sub">Tu operación de dropshipping, en automático.</p>
      <input type="password" name="pw" [(ngModel)]="password" placeholder="Contraseña" autofocus />
      @if (api.demo()?.password_hint; as hint) { <p class="sub">Contraseña de la demo: <b class="mono">{{ hint }}</b></p> }
      <button class="primary" [disabled]="busy()">Entrar</button>
      @if (error()) { <p class="err">{{ error() }}</p> }
    </form>
  `,
})
export class Login {
  protected api = inject(Api);
  private router = inject(Router);
  password = '';
  busy = signal(false);
  error = signal('');

  go() {
    this.busy.set(true);
    this.error.set('');
    this.api.login(this.password).subscribe({
      next: () => this.router.navigateByUrl('/resumen'),
      error: (e) => {
        this.busy.set(false);
        this.error.set(e.status === 503 ? 'Falta configurar ADMIN_PASSWORD y SECRET_KEY' : 'Contraseña incorrecta');
      },
    });
  }
}
