"""Verify the mobile explorer and reader with the system browser's CSS engine."""

from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from urllib.request import ProxyHandler, build_opener

try:
    from cli_environment import cli_environment
except ModuleNotFoundError:
    from tests.cli_environment import cli_environment
from richi import serve


@contextmanager
def browser_directory():
    directory = tempfile.TemporaryDirectory()
    try:
        yield Path(directory.name).resolve()
    finally:
        # Chrome helpers can finish writing the profile after the browser process exits.
        deadline = time.monotonic() + 5
        while True:
            try:
                directory.cleanup()
                break
            except OSError as err:
                if err.errno != errno.ENOTEMPTY or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)


class BrowserLayoutFixture:
    def layout_title(self, markup, prefix):
        names = (os.environ.get("CHROME_BIN"), "google-chrome", "chromium", "chromium-browser",
                 "chrome-headless-shell", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        chrome = next((path for name in names if name and (path := shutil.which(name))), None)
        if not chrome:
            self.skipTest("Chrome or Chromium is required to exercise the CSS layout")
        with browser_directory() as root:
            profile = root / "profile"
            page = root / "layout.html"
            page.write_text(markup, encoding="utf-8")

            # Chrome exposes the measured page title through its loopback DevTools endpoint.
            # A fresh profile lets this process allocate a port and keeps other browser tabs out.
            command = [chrome, "--headless", "--disable-gpu", "--no-first-run", "--use-mock-keychain",
                       "--disable-background-networking", "--disable-sync", "--remote-debugging-port=0",
                       "--remote-debugging-address=127.0.0.1", "--window-size=1440,900",
                       "--user-data-dir=" + str(profile), page.as_uri()]
            browser_env = {
                key: value
                for key, value in cli_environment(root).items()
                if not key.startswith("DYLD_")
            }
            with tempfile.TemporaryFile() as log, subprocess.Popen(
                command, stdout=subprocess.DEVNULL, stderr=log, env=browser_env,
            ) as browser:
                try:
                    deadline = time.monotonic() + 60
                    opener = build_opener(ProxyHandler({}))
                    last_targets = None
                    while browser.poll() is None and time.monotonic() < deadline:
                        try:
                            port = None
                            active_port = profile / "DevToolsActivePort"
                            if active_port.is_file():
                                lines = active_port.read_text().splitlines()
                                if lines:
                                    port = int(lines[0])
                            if port is None:
                                log.seek(0)
                                match = re.search(rb"ws://127\.0\.0\.1:(\d+)/", log.read())
                                if match:
                                    port = int(match.group(1))
                            if port is not None:
                                with opener.open("http://127.0.0.1:%d/json/list" % port, timeout=2) as response:
                                    targets = json.load(response)
                                last_targets = targets
                                for target in targets:
                                    title = target.get("title", "")
                                    if title.startswith(prefix):
                                        return title
                        except (OSError, ValueError):
                            pass  # The profile and loopback endpoint appear during startup.
                        time.sleep(0.05)
                    log.seek(0)
                    self.fail(
                        f"Chrome did not report the layout (targets={last_targets!r}). "
                        + log.read().decode(errors="replace")[-2000:]
                    )
                finally:
                    if browser.poll() is None:
                        browser.terminate()
                        try:
                            browser.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            browser.kill()


class StoragePanelLayoutTests(BrowserLayoutFixture, unittest.TestCase):
    def test_responsive_explorer_reader_and_comparison(self):
        markup = """<!doctype html><meta charset="utf-8">
              <iframe style="width:360px" srcdoc='
                <link rel="stylesheet" href="%s">
                <link rel="stylesheet" href="%s">
                <main class="st-catalog-grid is-single-pane">
                  <section class="st-list-col">Explorer</section>
                  <section class="st-inspector-col">Reader</section>
                </main><aside class="st-catalog-grid is-single-pane" style="width:180px">
                  <button class="st-prov-chip">Источник: Замеры поиска (v2) / tables/quantiles.csv</button>
                </aside>
                <button id="suggestion" class="st-suggest-item">
                  <span class="st-nav-item-text st-suggest-path"><strong></strong></span>
                  <span class="st-file-size">Файл v2</span>
                </button>
                <section id="file-tree" class="st-catalog-grid">
                  <div class="st-tree-row" style="--depth:2;box-sizing:border-box">
                    <button class="st-tree-main is-leaf">
                      <span class="st-tree-label"><span class="st-tree-icon">▫</span><span class="st-tree-text"></span></span>
                      <span class="st-file-size">20 Б</span>
                    </button>
                  </div>
                </section>
                <section class="st-viewer-toolbar" style="margin-inline:21px">
                  <div class="st-viewer-meta"><strong>report-alpha.md</strong><span>107 Б</span>
                    <button>URI файла</button><span title="SHA-256: digest">sha256:35c87924ab…</span></div>
                </section>
                <section class="st-viewer-toolbar" style="margin-inline:21px">
                  <div class="st-viewer-meta"><select class="st-file-switcher"><option>metrics.json (16 Б)</option></select>
                    <span>1/2</span><button>URI файла</button><span title="SHA-256: digest">sha256:35e9c583ea…</span></div>
                </section>
                <section class="st-viewer-card" style="height:340px">
                  <article class="st-md-box">
                    <p></p><div class="st-md-table"><table><tr><td></td></tr></table></div>
                  </article>
                </section>
                <section class="st-diff-wrap"><article class="st-card">
                  <div class="st-table-wrap"><table class="st-table">
                    <thead><tr><th>Изменение</th><th>Файл отчёта</th><th>Целевой источник</th></tr></thead>
                    <tbody>
                      <tr><td>+ Добавлен</td><td>conclusion.md</td><td><button class="st-prov-chip">Замеры поискового индекса FTS5 (fts-benchmark) (v2) · tables/quantiles.csv</button></td></tr>
                      <tr><td>− Убран</td><td>conclusion.md</td><td><button class="st-prov-chip">Замеры поискового индекса FTS5 (fts-benchmark) (v1) · tables/quantiles.csv</button></td></tr>
                    </tbody>
                  </table></div>
                  <table class="st-table st-changed-files">
                    <thead><tr><th>Путь файла</th><th>Статус</th><th>Размер</th></tr></thead>
                    <tbody><tr><td><button class="st-diff-path">metrics.json</button></td>
                      <td><span class="st-change">Изменён</span></td><td>16 Б → 16 Б<br>0 Б · изменён SHA-256</td></tr></tbody>
                  </table>
                  <div class="st-diff-split is-delimited"><section class="st-diff-side"><pre></pre></section>
                    <div class="st-sash"></div><section class="st-diff-side"><pre></pre></section></div>
                </article></section>'></iframe>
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
                  const paneResult = [explorer, reader, panes(), readableSource].join(' / ');
                  const measurements = [];
                  for (const width of [360, 390, 412, 1280]) {
                    frame.style.width = width + 'px';
                    const doc = frame.contentDocument;
                    const tree = doc.querySelector('#file-tree');
                    tree.classList.toggle('is-single-pane', width < 1280);
                    const leaf = tree.querySelector('.st-tree-main');
                    const label = leaf.querySelector('.st-tree-text');
                    const leafRange = doc.createRange();
                    const prefix = 'register-of-measurements-for-the-search-index-after-rebuild-in-the-european-region-';
                    const suggestion = doc.querySelector('#suggestion strong');
                    for (const region of ['north', 'south']) {
                      suggestion.textContent = 'regional/' + prefix + region + '.csv';
                      const suffix = doc.createRange();
                      suffix.setStart(suggestion.firstChild, suggestion.textContent.length - 9);
                      suffix.setEndAfter(suggestion.firstChild);
                      const box = suggestion.parentElement.getBoundingClientRect();
                      const readable = [...suffix.getClientRects()].every(r => r.left >= box.left - 1 &&
                        r.right <= box.right + 1 && r.bottom <= box.bottom + 1);
                      measurements.push('suggestion-' + region + ':' + width + ':' + readable);
                    }
                    for (const [sample, filename] of Object.entries({
                      short: 'metrics.json', control: prefix + 'control.txt',
                      treatment: prefix + 'treatment.txt', longest: 'x'.repeat(251) + '.txt',
                    })) {
                      label.textContent = filename;
                      leafRange.selectNodeContents(label);
                      const lines = [...leafRange.getClientRects()];
                      const box = label.getBoundingClientRect();
                      const size = leaf.querySelector('.st-file-size').getBoundingClientRect();
                      const short = sample === 'short';
                      const fits = lines.every(r => r.left >= box.left - 1 && r.right <= box.right + 1 &&
                        r.top >= box.top - 1 && r.bottom <= box.bottom + 1);
                      const readable = width === 1280 && !short
                        ? leaf.offsetHeight === 26 && label.scrollWidth > label.clientWidth
                        : fits && (short ? lines.length === 1 && leaf.offsetHeight === 26 : lines.length > 1);
                      measurements.push('tree-file-' + sample + ':' + width + ':' +
                        (readable && box.right <= size.left && size.right <= leaf.getBoundingClientRect().right));
                    }
                    const [single, bundle] = doc.querySelectorAll('.st-viewer-meta');
                    const name = single.querySelector('strong');
                    name.textContent = 'report-alpha.md';
                    measurements.push('reader-name:' + width + ':' + (name.scrollWidth <= name.clientWidth + 1));
                    // Four 254-byte directories and a four-byte filename reach the manifest's 1024-byte limit.
                    name.textContent = ('x'.repeat(254) + '/').repeat(4) + 'f.md';
                    const nameRange = doc.createRange();
                    nameRange.selectNodeContents(name);
                    const lines = [...nameRange.getClientRects()];
                    const nameBounds = name.getBoundingClientRect();
                    const fullPath = lines.length > 1 && lines.every(line => line.left >= nameBounds.left - 1 &&
                      line.right <= nameBounds.right + 1 && line.bottom <= nameBounds.bottom + 1);
                    measurements.push('reader-long-name:' + width + ':' + (width === 1280
                      ? frame.contentWindow.getComputedStyle(name).whiteSpace === 'nowrap' && name.scrollWidth > name.clientWidth
                      : fullPath));
                    for (const meta of [single, bundle]) {
                      const box = meta.getBoundingClientRect();
                      const controlsFit = [...meta.querySelectorAll('button, select')].every(control => {
                        const rect = control.getBoundingClientRect();
                        return rect.width > 0 && rect.left >= box.left - 1 && rect.right <= box.right + 1 &&
                          rect.top >= box.top - 1 && rect.bottom <= box.bottom + 1;
                      });
                      measurements.push((meta === single ? 'reader-uri:' : 'bundle-controls:') + width + ':' + controlsFit);
                    }
                    const report = doc.querySelector('.st-md-box');
                    const table = report.querySelector('.st-md-table');
                    report.querySelector('p').textContent = 'long-report-'.repeat(500);
                    const measuredCell = table.querySelector('td');
                    measuredCell.textContent = 'A  B ' + '1'.repeat(400);
                    report.scrollTop = report.scrollHeight;
                    table.scrollLeft = table.scrollWidth;
                    measurements.push('markdown:' + width + ':' + (report.scrollTop > 0 && table.scrollLeft > 0 &&
                      measuredCell.innerText.startsWith('A  B ') &&
                      report.scrollWidth <= report.clientWidth + 1 &&
                      table.getBoundingClientRect().right <= doc.documentElement.clientWidth));
                    const view = doc.querySelector('.st-table-wrap');
                    const bounds = view.getBoundingClientRect();
                    const rows = [...view.querySelectorAll('tbody tr')];
                    const readable = rows.every(row => [...row.cells].every(cell => {
                      const label = cell.querySelector('button') || cell;
                      const range = doc.createRange();
                      range.selectNodeContents(label);
                      const rects = [...range.getClientRects()];
                      const fits = rects.length && rects.every(rect =>
                        rect.left >= bounds.left - 1 && rect.right <= bounds.right + 1);
                      return fits && label.scrollWidth <= label.clientWidth + 1 &&
                        (width !== 1280 || rects.length === 1);
                    }));
                    measurements.push('sources:' + width + ':' + readable);
                    const path = doc.querySelector('.st-diff-path');
                    const status = doc.querySelector('.st-change');
                    const range = doc.createRange();
                    path.textContent = 'metrics.json';
                    range.selectNodeContents(path);
                    const shortFits = range.getClientRects().length === 1;
                    range.selectNodeContents(status);
                    measurements.push('file-and-status:' + width + ':' + (shortFits && range.getClientRects().length === 1));
                    path.textContent = 'архив/' + 'выборка'.repeat(14) + '.json';
                    measurements.push('long-path:' + width + ':' + (path.scrollWidth <= path.clientWidth + 1 &&
                      path.getBoundingClientRect().right <= doc.documentElement.clientWidth));
                    const sides = [...doc.querySelectorAll('.st-diff-side pre')];
                    const csvFits = sides.every(pre => {
                      pre.textContent = 'ID-01,' + '1234567890,'.repeat(30) + '8.4';
                      return (pre.scrollWidth <= pre.clientWidth + 1) === (width < 600);
                    });
                    measurements.push('csv:' + width + ':' + csvFits);
                    if (width < 600) {
                      const split = doc.querySelector('.st-diff-split');
                      split.classList.add('is-unwrapped');
                      const intact = sides.every(pre => {
                        pre.textContent = ['status', 'northwest', 'checked'].join('\\t').repeat(12);
                        pre.scrollLeft = pre.scrollWidth;
                        return pre.scrollWidth > pre.clientWidth && pre.scrollLeft > 0 &&
                          pre.getBoundingClientRect().right <= doc.documentElement.clientWidth;
                      });
                      measurements.push('unwrapped-tsv:' + width + ':' + intact);
                      split.classList.remove('is-unwrapped');
                    }
                    if (width < 860) {
                      frame.style.height = '800px';
                      for (const pre of sides) {
                        pre.textContent = Array.from({length:150}, (_, i) => 'north,' + i).join('\\n');
                      }
                      sides[0].scrollIntoView({block:'start'});
                      const starts = sides.map(pre => pre.getBoundingClientRect().top);
                      const compareBoth = starts.every(top => top >= -1 && top + 32 < frame.contentWindow.innerHeight);
                      const scrollBoth = sides.every(pre => {
                        pre.scrollTop = pre.scrollHeight;
                        return pre.scrollTop > 0 && pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 1;
                      });
                      measurements.push('long-csv:' + width + ':' + (compareBoth && scrollBoth));
                    }
                  }
                  document.title = 'panes=' + paneResult + ';diff=' + measurements.join(',');
                };
              </script>""" % ((serve.BASE / "storage-panel.css").as_uri(),
                              (serve.BASE / "map_assets" / "markdown.css").as_uri())
        title = self.layout_title(markup, "panes=")
        panes, measurements = title.split(";diff=")
        self.assertEqual(panes, "panes=Explorer / Reader / Explorer+Reader / true")
        for measurement in measurements.split(","):
            case, width, readable = measurement.split(":")
            with self.subTest(case=case, viewport=width):
                self.assertEqual(readable, "true")


if __name__ == "__main__":
    unittest.main()
