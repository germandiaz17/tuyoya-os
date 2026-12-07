/** TuyOS logo as an inline SVG component. */

import { Component, input } from '@angular/core';

/** TuyOS monogram: a "T" with a status dot at the end of its top bar. */
@Component({
  selector: 'app-logo',
  template: `
    <svg [attr.width]="size()" [attr.height]="size()" viewBox="0 0 32 32" role="img" aria-label="TuyOS">
      <rect width="32" height="32" rx="8" fill="var(--accent)" />
      <path d="M8 10.5H18.5M13.25 10.5V23.5" fill="none" stroke="#fff" stroke-width="4" stroke-linecap="round" />
      <circle cx="25" cy="10.5" r="2.25" fill="#fff" />
    </svg>
  `,
  styles: [':host { display: inline-flex; flex-shrink: 0; line-height: 0; }'],
})
export class Logo {
  size = input(30);
}
