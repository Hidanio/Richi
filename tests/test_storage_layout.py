"""Verify the mobile explorer and reader with the system browser's CSS engine."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from urllib.request import ProxyHandler, build_opener

from cli_environment import cli_environment
from richi import serve


class StoragePanelLayoutTests(unittest.TestCase):
    def test_mobile_explorer_and_reader_alternate_while_desktop_keeps_both(self):
        names = (os.environ.get("CHROME_BIN"), "google-chrome", "chromium", "chromium-browser",
                 "chrome-headless-shell", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        chrome = next((path for name in names if name and (path := shutil.which(name))), None)
        if not chrome:
            self.skipTest("Chrome or Chromium is required to exercise the CSS layout")
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            profile = root / "profile"
            page = root / "layout.html"
            page.write_text("""<!doctype html><meta charset="utf-8">
              <iframe style="width:360px" srcdoc='
                <link rel="stylesheet" href="%s">
                <main class="st-catalog-grid is-single-pane">
                  <section class="st-list-col">Explorer</section>
                  <section class="st-inspector-col">Reader</section>
                </main><aside class="st-catalog-grid is-single-pane" style="width:180px">
                  <button class="st-prov-chip">Источник: Замеры поиска (v2) / tables/quantiles.csv</button>
                </aside>'></iframe>
              <script>
                window.onload = () => {
                  const frame = document.querySelector('iframe');
                  const grid = frame.contentDocument.querySelector('main');
                  const panes = () => Array.from(grid.children)
                    .filter(el => el.getBoundingClientRect().width > 0)
                    .map(el => el.textContent).join('+');
                  const chip = frame.contentDocument.querySelector('.st-prov-chip');
                  const readableSource = chip.scrollWidth <= chip.clientWidth && chip.offsetHeight >= 36;
                  const explorer = panes();
                  grid.classList.add('is-mobile-detail');
                  const reader = panes();
                  frame.style.width = '1280px';
                  grid.classList.remove('is-single-pane', 'is-mobile-detail');
                  document.title = 'panes=' + [explorer, reader, panes(), readableSource].join(' / ');
                };
              </script>""" % (serve.BASE / "storage-panel.css").as_uri(), encoding="utf-8")

            # Chrome exposes the measured page title through its loopback DevTools endpoint.
            # A fresh profile lets this process allocate a port and keeps other browser tabs out.
            command = [chrome, "--headless", "--disable-gpu", "--no-first-run", "--use-mock-keychain",
                       "--disable-background-networking", "--disable-sync", "--remote-debugging-port=0",
                       "--remote-debugging-address=127.0.0.1", "--window-size=1440,900",
                       "--user-data-dir=" + str(profile), page.as_uri()]
            with tempfile.TemporaryFile() as log, subprocess.Popen(
                command, stdout=subprocess.DEVNULL, stderr=log, env=cli_environment(root),
            ) as browser:
                try:
                    deadline = time.monotonic() + 20
                    opener = build_opener(ProxyHandler({}))
                    while browser.poll() is None and time.monotonic() < deadline:
                        try:
                            lines = (profile / "DevToolsActivePort").read_text().splitlines()
                            if lines:
                                with opener.open("http://127.0.0.1:%s/json/list" % int(lines[0]), timeout=1) as response:
                                    targets = json.load(response)
                                for target in targets:
                                    title = target.get("title", "")
                                    if target.get("url") == page.as_uri() and title.startswith("panes="):
                                        self.assertEqual(title, "panes=Explorer / Reader / Explorer+Reader / true")
                                        return
                        except OSError:
                            pass  # The profile and loopback endpoint appear during startup.
                        time.sleep(0.05)
                    log.seek(0)
                    self.fail("Chrome did not report the pane layout. " + log.read().decode(errors="replace")[-2000:])
                finally:
                    if browser.poll() is None:
                        browser.terminate()
                        try:
                            browser.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            browser.kill()


if __name__ == "__main__":
    unittest.main()
