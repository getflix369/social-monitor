import os
import sys
import time
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError


def wake_app(url: str) -> None:
    print(f"[KeepAlive] Opening: {url}")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(6000)

        # Check main page and any iframes for Streamlit Cloud sleep button
        wake_selectors = [
            "button:has-text('Yes, get this app back up!')",
            "button:has-text('get this app back up')",
            "[data-testid='wakeup-button-viewer']",
            "[data-testid='wakeup-button-owner']",
        ]

        clicked = False
        for target in [page, *page.frames]:
            for sel in wake_selectors:
                try:
                    btn = target.locator(sel).first
                    if btn.is_visible(timeout=2000):
                        print(f"[KeepAlive] App was asleep. Clicking wake button ({sel})...")
                        btn.click()
                        clicked = True
                        break
                except Exception:
                    continue
            if clicked:
                break

        if clicked:
            print("[KeepAlive] Waiting up to 90s for app to finish waking up...")
            page.wait_for_timeout(30000)
            for _ in range(12):
                body_text = ""
                try:
                    body_text = page.inner_text("body")
                except Exception:
                    pass
                if "has gone to sleep" not in body_text.lower() and "oven" not in body_text.lower():
                    break
                time.sleep(5)
        else:
            print("[KeepAlive] App is already awake. Keeping WebSocket session active for 15s...")
            page.wait_for_timeout(15000)

        print(f"[KeepAlive] Final page title: {page.title()}")
        browser.close()


if __name__ == "__main__":
    app_url = os.environ.get("STREAMLIT_APP_URL", "").strip()
    if not app_url:
        print("[KeepAlive] ERROR: STREAMLIT_APP_URL secret is not set.")
        sys.exit(1)
    wake_app(app_url)
