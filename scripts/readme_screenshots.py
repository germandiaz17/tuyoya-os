#!/usr/bin/env python3
"""README screenshots (1440x900 light theme + a 390x844 mobile one) from a RUNNING demo.

    BASE_URL=http://localhost:8081 python3 scripts/readme_screenshots.py [--out docs/img]
Resets the demo data, runs the 8-step script once (so the order has a real MCP trace) and
writes resumen, pedidos, pedido-historial-mcp, chat, integraciones and pedidos-movil (PNG,
each under 400 KB). Reuses the helpers of scripts/screenshots.py.
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
import screenshots as S  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "docs" / "img"))
    out = Path(ap.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    raw = Path(tempfile.mkdtemp(prefix="tuyos-readme-"))
    base = S.BASE
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1440, "height": 900}, locale="es-CO",
                                  timezone_id="America/Bogota")
        ctx.add_init_script("localStorage.setItem('tuyos-theme','light')")
        ctx.add_init_script(
            "document.addEventListener('DOMContentLoaded',()=>{const s=document.createElement('style');"
            "s.textContent='.flash{display:none !important}';document.head.appendChild(s);});")
        pg = ctx.new_page()
        S.login(pg)
        S.dismiss_onboarding(pg)
        S.open_demo(pg)
        S.reset_data(pg)
        for i in range(len(S.STEPS)):
            S.run_step(pg, i)
        order_no = pg.locator("li.step").first.locator(".res .mono").first.inner_text().strip()

        pg.goto(f"{base}/resumen")
        S.settle(pg, 1800)
        S.dismiss_onboarding(pg)
        pg.screenshot(path=str(raw / "resumen.png"))

        pg.goto(f"{base}/pedidos")
        S.settle(pg, 1500)
        pg.screenshot(path=str(raw / "pedidos.png"))

        S.open_order_drawer(pg, order_no)
        trace = pg.locator("app-tool-trace")
        trace.locator("li.tr").filter(has_text="create_order").first.locator("summary").click()
        pg.wait_for_timeout(500)
        # Scroll only the drawer (its nearest scrollable ancestor), never the page.
        pg.evaluate("""() => {
            const t = document.querySelector('app-tool-trace');
            let a = t.parentElement;
            while (a && a.scrollHeight <= a.clientHeight + 1) a = a.parentElement;
            if (a) a.scrollTop += t.getBoundingClientRect().top - a.getBoundingClientRect().top - 70;
            window.scrollTo(0, 0);
        }""")
        pg.wait_for_timeout(600)
        pg.screenshot(path=str(raw / "pedido-historial-mcp.png"))

        pg.goto(f"{base}/chats")
        S.settle(pg, 1500)
        pg.get_by_text("Diana Herrera").first.click()
        S.settle(pg, 1500)
        pg.screenshot(path=str(raw / "chat.png"))

        pg.goto(f"{base}/integraciones")
        S.settle(pg, 1800)
        pg.screenshot(path=str(raw / "integraciones.png"))

        mob = browser.new_context(viewport={"width": 390, "height": 844}, locale="es-CO",
                                  timezone_id="America/Bogota", device_scale_factor=2, is_mobile=True)
        mob.add_init_script("localStorage.setItem('tuyos-theme','light')")
        mp = mob.new_page()
        S.login(mp)
        S.dismiss_onboarding(mp)
        mp.goto(f"{base}/pedidos")
        S.settle(mp, 1500)
        mp.screenshot(path=str(raw / "pedidos-movil.png"))
        browser.close()
    for name in ("resumen", "pedidos", "pedido-historial-mcp", "chat", "integraciones", "pedidos-movil"):
        S.quantize_png(raw / f"{name}.png", out / f"{name}.png")
        print(f"{name}.png: {(out / f'{name}.png').stat().st_size // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
