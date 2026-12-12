/**
 * Routes of the panel. Every page is lazy-loaded and, except /login, guarded by `authed`
 * (a token in localStorage). Unknown paths and the root go to /resumen ("Hoy").
 * /demo is routed always; the nav link only appears when the backend reports demo mode.
 */

import { inject } from '@angular/core';
import { CanActivateFn, Router, Routes } from '@angular/router';
import { Api } from './api';

const authed: CanActivateFn = () => inject(Api).loggedIn() || inject(Router).parseUrl('/login');

export const routes: Routes = [
  { path: 'login', loadComponent: () => import('./pages/login').then((m) => m.Login) },
  { path: 'resumen', canActivate: [authed], loadComponent: () => import('./pages/summary').then((m) => m.SummaryPage) },
  { path: 'pedidos', canActivate: [authed], loadComponent: () => import('./pages/orders').then((m) => m.Orders) },
  { path: 'chats', canActivate: [authed], loadComponent: () => import('./pages/inbox').then((m) => m.Inbox) },
  { path: 'chats/:phone', canActivate: [authed], loadComponent: () => import('./pages/inbox').then((m) => m.Inbox) },
  { path: 'stock', canActivate: [authed], loadComponent: () => import('./pages/stock').then((m) => m.StockPage) },
  { path: 'metrics', canActivate: [authed], loadComponent: () => import('./pages/metrics').then((m) => m.MetricsPage) },
  { path: 'transportadoras', canActivate: [authed], loadComponent: () => import('./pages/carriers').then((m) => m.CarriersPage) },
  { path: 'tablero', canActivate: [authed], loadComponent: () => import('./pages/board').then((m) => m.Board) },
  { path: 'integraciones', canActivate: [authed], loadComponent: () => import('./pages/integrations').then((m) => m.Integrations) },
  { path: 'demo', canActivate: [authed], loadComponent: () => import('./pages/demo').then((m) => m.DemoPage) },
  { path: '', pathMatch: 'full', redirectTo: 'resumen' },
  { path: '**', redirectTo: 'resumen' },
];
