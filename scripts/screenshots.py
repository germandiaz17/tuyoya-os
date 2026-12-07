#!/usr/bin/env python3
"""Regenerate docs/assets/* from a RUNNING demo (DEMO_MODE=true, no real Dropi/WhatsApp/Shopify).

Needs: Playwright for Python with Chromium, Pillow and ffmpeg. The app is driven through the
real UI, so every image shows what the demo really produced; nothing is mocked here.
    BASE_URL=http://localhost:8081 python3 scripts/screenshots.py [--out docs/assets]
Writes demo-flujo.gif (960 px wide, 6 fps, ~28 s) and 1280x800 dark-theme PNGs:
demo-guion, pedido-traza-mcp, integraciones-mcp, riesgo-r3, hoy-resumen.
Only the demo seed data is visible (phones 3000000xxx, fictitious names). Review each image
before committing it.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image
from playwright.sync_api import Page, sync_playwright

BASE = os.environ.get("BASE_URL", "http://localhost:8081").rstrip("/")
PASSWORD = os.environ.get("ADMIN_PASSWORD", "demo")
ROOT = Path(__file__).resolve().parent.parent
# Button texts of the 8-step script (frontend/src/app/pages/demo.ts, SCRIPT[].cta).
STEPS = [
    "Crear pedido", "Confirmar como cliente", "Enviar confirmados a Dropi", "Simular GUIA GENERADA",
    "Simular EN TRANSITO", "Simular NOVEDAD", "Responder como cliente", "Simular ENTREGADO",
]
MAX_PNG_BYTES = 400 * 1024


def settle(pg: Page, ms: int = 900) -> None:
    try:
        pg.wait_for_load_state("networkidle", timeout=5000)
    except Exception:
        pass
    pg.wait_for_timeout(ms)


def login(pg: Page) -> None:
    pg.goto(f"{BASE}/login")
    pg.fill("input[name=pw]", PASSWORD)
    pg.keyboard.press("Enter")
    pg.wait_for_url("**/resumen", timeout=20000)
    settle(pg)


def dismiss_onboarding(pg: Page) -> None:
    btn = pg.get_by_role("button", name="Listo")
    if btn.count():
        btn.first.click()
        pg.wait_for_timeout(300)


def open_demo(pg: Page) -> None:
    pg.goto(f"{BASE}/demo")
    settle(pg, 1200)


def reset_data(pg: Page) -> None:
    pg.once("dialog", lambda d: d.accept())
    pg.get_by_role("button", name="Reiniciar datos de demo").click()
    pg.get_by_text("Datos de demo reiniciados").wait_for(state="attached", timeout=20000)
    pg.wait_for_timeout(500)
    pg.evaluate("window.scrollTo(0, 0)")


def run_step(pg: Page, i: int) -> None:
    done_before = pg.locator("li.step.done").count()
    pg.locator("li.step.cur").get_by_role("button", name=STEPS[i], exact=True).click()
    pg.wait_for_function(
        "n => document.querySelectorAll('li.step.done').length > n", arg=done_before, timeout=45000)
    pg.wait_for_timeout(1200)
    pg.locator("li.step").nth(i).scroll_into_view_if_needed()
    pg.wait_for_timeout(3500)  # lets the toast fade before the frame


def shot(pg: Page, path: Path) -> None:
    pg.screenshot(path=str(path))


def quantize_png(src: Path, dst: Path) -> None:
    img = Image.open(src).convert("RGB")
    for colors in (256, 192, 128, 96, 64):
        q = img.quantize(colors=colors, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        q.save(dst, optimize=True)
        if dst.stat().st_size < MAX_PNG_BYTES:
            return
    raise SystemExit(f"{dst.name} sigue pesando {dst.stat().st_size} bytes")


def make_gif(frames: list[Path], out: Path, seconds_each: float = 2.7) -> None:
    ff = shutil.which("ffmpeg")
    if not ff:
        raise SystemExit("ffmpeg no está instalado")
    with tempfile.TemporaryDirectory() as td:
        lst = Path(td) / "frames.txt"
        lines = []
        for f in frames:
            lines += [f"file '{f}'", f"duration {seconds_each}"]
        lines.append(f"file '{frames[-1]}'")
        lst.write_text("\n".join(lines), encoding="utf-8")
        pal = Path(td) / "pal.png"
        vf = "fps=6,scale=960:-1:flags=lanczos"
        subprocess.run([ff, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
                        "-vf", f"{vf},palettegen=stats_mode=diff", str(pal)], check=True)
        subprocess.run([ff, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-i", str(pal),
                        "-lavfi", f"{vf}[x];[x][1:v]paletteuse=dither=none:diff_mode=rectangle",
                        "-loop", "0", str(out)], check=True)
    mb = out.stat().st_size / 1e6
    print(f"{out.name}: {mb:.1f} MB")
    if mb >= 8:
        raise SystemExit("el GIF supera 8 MB")


def open_order_drawer(pg: Page, number: str) -> None:
    pg.goto(f"{BASE}/pedidos")
    settle(pg, 1000)
    pg.get_by_text(number, exact=False).first.click()
    settle(pg, 1200)


def scroll_drawer_to(pg: Page, selector: str) -> bool:
    loc = pg.locator(selector)
    if not loc.count():
        return False
    loc.first.scroll_into_view_if_needed()
    pg.wait_for_timeout(500)
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "docs" / "assets"))
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    raw = Path(tempfile.mkdtemp(prefix="tuyos-shots-"))
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context(viewport={"width": 1280, "height": 800}, locale="es-CO",
                                      timezone_id="America/Bogota")
            ctx.add_init_script("localStorage.setItem('tuyos-theme','dark')")
            pg = ctx.new_page()
            # Hide the transient toast only (cosmetic); no data is touched.
            ctx.add_init_script(
                "document.addEventListener('DOMContentLoaded',()=>{const s=document.createElement('style');"
                "s.textContent='.flash{display:none !important}';document.head.appendChild(s);});")
            login(pg)
            dismiss_onboarding(pg)
            open_demo(pg)
            reset_data(pg)
            frames: list[Path] = []
            f0 = raw / "f00.png"
            shot(pg, f0)
            frames.append(f0)
            order_no = ""
            for i in range(len(STEPS)):
                run_step(pg, i)
                if i == 0:
                    order_no = pg.locator("li.step").first.locator(".res .mono").first.inner_text().strip()
                f = raw / f"f{i + 1:02d}.png"
                shot(pg, f)
                frames.append(f)
                if i == 2:  # order created in Dropi through the MCP session
                    pg.locator("li.step").nth(1).evaluate(
                        "e => { e.scrollIntoView({block: 'start'}); window.scrollBy(0, -48); }")
                    pg.wait_for_timeout(400)
                    shot(pg, raw / "demo-guion.png")
            # Order trace (tool_call events) of the order the script just created.
            open_order_drawer(pg, order_no)
            if not scroll_drawer_to(pg, "app-tool-trace"):
                print("AVISO: no hay traza tool_call visible en el pedido", file=sys.stderr)
            shot(pg, raw / "pedido-traza-mcp.png")
            frames.append(raw / "pedido-traza-mcp.png")
            # Integrations page.
            pg.goto(f"{BASE}/integraciones")
            settle(pg, 1500)
            shot(pg, raw / "integraciones-mcp.png")
            # R3 scenario: risky customer.
            open_demo(pg)
            pg.get_by_role("button", name="Reiniciar guion").click()
            pg.wait_for_timeout(500)
            pg.locator("select[name=scenario]").select_option(label="Cliente riesgoso (R3)")
            run_step(pg, 0)
            risky_no = pg.locator("li.step").first.locator(".res .mono").first.inner_text().strip()
            open_order_drawer(pg, risky_no)
            shot(pg, raw / "riesgo-r3.png")
            # Daily summary.
            pg.goto(f"{BASE}/resumen")
            settle(pg, 1800)
            dismiss_onboarding(pg)
            pg.evaluate("window.scrollTo(0, 0)")
            shot(pg, raw / "hoy-resumen.png")
            browser.close()
        for name in ("demo-guion", "pedido-traza-mcp", "integraciones-mcp", "riesgo-r3", "hoy-resumen"):
            quantize_png(raw / f"{name}.png", out / f"{name}.png")
            print(f"{name}.png: {(out / f'{name}.png').stat().st_size // 1024} KB")
        make_gif(frames, out / "demo-flujo.gif")
    finally:
        shutil.rmtree(raw, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
