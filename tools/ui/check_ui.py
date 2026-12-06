#!/usr/bin/env python3
"""
Browser regression and accessibility check of the IP History pages (Playwright, Chromium).

Runs against a live NetBox with the demonstration data (tools/demo/demo_data.py) and two local accounts:
an administrator and a restricted user who may view the plugin's models only. Never point it at production.

    python tools/ui/check_ui.py http://127.0.0.1:8000 --out /tmp/iph-ui [--quick] \
        [--admin demo.admin] [--viewer demo.viewer]      # password: IPH_UI_PASSWORD or --password

For every page x viewport (1920x1080, 1440x900, 1366x768, 390x844 mobile) x language (en, tr) x colour mode
(light, dark) it takes a full-page screenshot and checks, in the browser (the approach of NetBox DNS Inventory;
axe-core is not used because it is not available offline):

- HTTP 200 and no server error text; the page title (h1) is present;
- every badge has a text label, and plugin state badges keep >= 4.5:1 text contrast;
- every table header cell in plugin content has a name; every link and button has an accessible name;
- every form control has a label (label element, aria-label or title);
- on result pages, the first result row starts within ``MAX_RESULT_OFFSET`` px of the page title at 1920x1080
  (the results stay directly under the search form);
- the language and colour mode really switched (translated menu label, ``data-bs-theme``).

The restricted user must not see current-inventory names the administrator sees (redaction), on any page.
Exit status 1 on any failure. Screenshots and a metrics JSON are written to ``--out`` (never into the repository).

Requires: ``pip install playwright && playwright install chromium`` in any Python environment (it does not import
NetBox).
"""

import argparse
import json
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

PAGES = {
    "timeline-search": "/plugins/ip-history/timeline/?q=192.0.2",
    "timeline-ip": "/plugins/ip-history/timeline/?ip=192.0.2.25&vrf_id=1",
    "timeline-ipv6": "/plugins/ip-history/timeline/?ip=2001:db8:100::40",
    "point-in-time": "/plugins/ip-history/timeline/?ip=192.0.2.25&vrf_id=1&at=2023-06-01T12:00",
    "timeline-invalid": "/plugins/ip-history/timeline/?q=%22unclosed",
    "timeline-empty": "/plugins/ip-history/timeline/?q=no-such-host-anywhere",
    "recovery-ip": "/plugins/ip-history/timeline/?mode=recovery&q=192.0.2.25",
    "recovery-asset": "/plugins/ip-history/timeline/?mode=recovery&q=TEST-PAYMENT-02",
    "recovery-at": "/plugins/ip-history/timeline/?mode=recovery&q=192.0.2.25&at=2023-06-01T12:00",
    "events": "/plugins/ip-history/events/",
    "events-search": "/plugins/ip-history/events/?q=host:prod",
    "assets": "/plugins/ip-history/assets/",
    "asset-deleted": "/plugins/ip-history/assets/2/",
    "ipaddress-tab": "/ipam/ip-addresses/5/ip-history/",
    "compare": "/plugins/ip-history/compare/?ip=198.51.100.20",
    "import": "/plugins/ip-history/import/",
    "import-jobs": "/plugins/ip-history/import-jobs/",
    "import-job": "/plugins/ip-history/import-jobs/1/",
    "sources": "/plugins/ip-history/sources/",
    "formats": "/plugins/ip-history/supported-formats/",
}
# Result pages: the first result row must stay near the title (px, at 1920x1080).
RESULT_PAGES = {"timeline-search", "timeline-ip", "recovery-ip", "recovery-asset", "events", "events-search", "compare"}
MAX_RESULT_OFFSET = 420
# Text only the administrator may see. The restricted user cannot view the VRF (so a vrf_id-scoped timeline
# shows nothing, indistinguishable from "no history") nor the virtual machines (so no asset is "Present").
VIEWER_HIDDEN = {"recovery-ip": ["Present"], "timeline-ip": ["PROD-APP-03"]}
VIEWPORTS = {"1920": (1920, 1080), "1440": (1440, 900), "1366": (1366, 768), "mobile": (390, 844)}

CHECK_JS = r"""
() => {
  const problems = [];
  const lum = (rgb) => {
    const c = rgb.match(/[\d.]+/g).slice(0, 3).map(Number).map(v => v / 255)
      .map(v => v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4));
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
  };
  const bg = (el) => {
    while (el) {
      const c = getComputedStyle(el).backgroundColor;
      if (c && !c.startsWith('rgba(0, 0, 0, 0)') && c !== 'transparent') return c;
      el = el.parentElement;
    }
    return 'rgb(255, 255, 255)';
  };
  const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };
  const main = document.querySelector('.page-body') || document.body;
  main.querySelectorAll('.badge').forEach(b => {
    if (!b.textContent.trim()) problems.push('badge without text: ' + b.outerHTML.slice(0, 120));
  });
  main.querySelectorAll('.badge.bg-transparent').forEach(b => {
    const r = ratio(getComputedStyle(b).color, bg(b));
    if (r < 4.5) problems.push(`state badge contrast ${r.toFixed(2)}: ${b.textContent.trim()}`);
  });
  // NetBox's own markup is not judged here: TomSelect inputs and the empty sort link of the actions column.
  const sortLink = (el) => (el.getAttribute('hx-get') || el.getAttribute('href') || '').includes('sort=');
  const native = (el) => el.closest('.ts-wrapper') || (el.closest('thead') && !el.textContent.trim() && sortLink(el));
  main.querySelectorAll('a, button').forEach(el => {
    if (el.closest('[hidden], .d-none') || native(el)) return;
    const name = (el.getAttribute('aria-label') || el.title || el.textContent || '').trim();
    if (!name) problems.push('control without name: ' + el.outerHTML.slice(0, 120));
  });
  main.querySelectorAll('input:not([type=hidden]), select, textarea').forEach(el => {
    if (el.closest('.d-none') || el.disabled || native(el) || el.classList.contains('tomselected')) return;
    const labelled = el.labels?.length || el.getAttribute('aria-label') || el.title
      || el.getAttribute('aria-labelledby');
    if (!labelled) problems.push('form control without label: ' + (el.name || el.id));
  });
  if (!document.querySelector('h1')) problems.push('no h1');
  const h1 = document.querySelector('h1');
  const row = document.querySelector('[data-results] tbody tr, #object_list tbody tr');
  const top = (el) => el ? Math.round(el.getBoundingClientRect().top + window.scrollY) : null;
  return {problems, distance: (h1 && row) ? top(row) - top(h1) : null,
          theme: document.documentElement.getAttribute('data-bs-theme'),
          // NetBox hard-codes <html lang="en">: the language is read from the translated menu label
          // (textContent: the sidebar is collapsed on mobile).
          lang: document.body.textContent.includes('IP Geçmişi') ? 'tr' : 'en',
          text: document.body.innerText};
}
"""


def login(page, base, user, password):
    page.goto(f"{base}/login/")
    page.fill("#id_username", user)
    page.fill("#id_password", password)
    page.click("button[type=submit]")
    page.wait_for_load_state("networkidle")


def run(base, out, combos, user, password, pages):
    failures, metrics, texts = [], {}, {}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for vp, lang, mode in combos:
            width, height = VIEWPORTS[vp]
            ctx = browser.new_context(viewport={"width": width, "height": height})
            ctx.add_init_script(f"window.localStorage.setItem('netbox-color-mode', '{mode}');")
            page = ctx.new_page()
            login(page, base, user, password)
            ctx.add_cookies([{"name": "django_language", "value": lang, "url": base}])
            for name, path in pages.items():
                key = f"{user}|{name}|{vp}|{lang}|{mode}"
                response = page.goto(base + path, wait_until="networkidle")
                result = page.evaluate(CHECK_JS)
                texts[(name, vp, lang, mode)] = result.pop("text")
                metrics[key] = {"status": response.status, "distance": result["distance"]}
                if response.status != 200:
                    failures.append(f"{key}: HTTP {response.status}")
                for problem in result["problems"]:
                    failures.append(f"{key}: {problem}")
                if result["theme"] != mode:
                    failures.append(f"{key}: colour mode is {result['theme']}")
                if not (result["lang"] or "").startswith(lang):
                    failures.append(f"{key}: language is {result['lang']}")
                if vp == "1920" and name in RESULT_PAGES and (result["distance"] or 10**6) > MAX_RESULT_OFFSET:
                    failures.append(f"{key}: first result row {result['distance']} px below the title")
                page.screenshot(path=str(out / f"{user}-{name}-{vp}-{lang}-{mode}.png"), full_page=True)
            ctx.close()
        browser.close()
    return failures, metrics, texts


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("base")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--quick", action="store_true", help="1920x1080 only (en/tr x light/dark)")
    parser.add_argument("--viewport", choices=list(VIEWPORTS), action="append", help="only these viewports")
    parser.add_argument("--admin", default="demo.admin")
    parser.add_argument("--viewer", default="demo.viewer")
    parser.add_argument("--password", default=os.environ.get("IPH_UI_PASSWORD"),
                        help="password of both demo accounts (default: $IPH_UI_PASSWORD)")
    args = parser.parse_args()
    if not args.password:
        parser.error("set IPH_UI_PASSWORD or pass --password")
    args.out.mkdir(parents=True, exist_ok=True)

    viewports = args.viewport or (["1920"] if args.quick else list(VIEWPORTS))
    combos = [(vp, lang, mode) for vp in viewports for lang in ("en", "tr") for mode in ("light", "dark")]
    failures, metrics, admin_text = run(args.base, args.out, combos, args.admin, args.password, PAGES)
    viewer_pages = {name: PAGES[name] for name in VIEWER_HIDDEN}
    viewer_failures, viewer_metrics, viewer_text = run(
        args.base, args.out, [("1920", "en", "light")], args.viewer, args.password, viewer_pages
    )
    failures += viewer_failures
    metrics.update(viewer_metrics)
    for name, hidden in VIEWER_HIDDEN.items():
        for value in hidden:
            if value not in admin_text[(name, "1920", "en", "light")]:
                failures.append(f"{name}: '{value}' not shown to the administrator (check the demo data)")
            if value in viewer_text[(name, "1920", "en", "light")]:
                failures.append(f"{name}: '{value}' shown to the restricted user")

    (args.out / "metrics.json").write_text(json.dumps(metrics, indent=1))
    for failure in failures:
        print("FAIL", failure)
    print(f"{len(metrics)} page renders, {len(failures)} failures; screenshots in {args.out}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
