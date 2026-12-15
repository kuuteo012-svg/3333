"""Local browser readiness only. No navigation, clicks, or remote requests."""
import sys

def main():
    try:
        port = int(sys.argv[1])
        if not 1 <= port <= 65535: raise ValueError('invalid port')
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f'http://127.0.0.1:{port}', timeout=15000)
            count = sum(len(c.pages) for c in browser.contexts)
            print(f'[OK] Playwright Attach: {len(browser.contexts)} context(s), {count} tab(s).')
            # Do not call browser.close(): preserve the user's running Edge.
        return 0
    except Exception as e:
        print(f'[LOI] Playwright Attach: {type(e).__name__}.')
        return 1

if __name__ == '__main__':
    raise SystemExit(main())
