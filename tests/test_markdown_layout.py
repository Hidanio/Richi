"""Check the shared reader in actual tracker and map styles at several widths."""

import html
import json
import re
import unittest

from richi import serve
try:
    from test_storage_layout import BrowserLayoutFixture
except ModuleNotFoundError:
    from tests.test_storage_layout import BrowserLayoutFixture


def reader_frame(name, body, *, page=None):
    head = (serve.BASE / ((page or name) + ".html")).read_text(encoding="utf-8").split("</head>")[0]
    head = re.sub(r"<script[^>]*></script>", "", head)
    head = head.replace('href="/assets/', 'href="/map_assets/').replace('href="/', 'href="' + serve.BASE.as_uri() + '/')
    reader = (serve.BASE / "map_assets" / "markdown.js").as_uri()
    source = f'{head}<script src="{reader}"></script></head><body>{body}</body>'
    return f'<iframe id="{name}" height="850" srcdoc="{html.escape(source)}"></iframe>'


class MarkdownLayoutTests(BrowserLayoutFixture, unittest.TestCase):
    def test_long_lines_wrap_and_only_wide_blocks_scroll(self):
        tracker = reader_frame("tracker", """
            <main><div id="items"><article class="card detail-card"><div class="detail-grid">
              <div class="detail-main"><div class="detail-zone"><section class="checkpoint-panel"></section></div></div>
              <aside class="detail-rail"></aside>
            </div></article></div></main>""")
        sidebar = reader_frame("map", """
            <div class="shell"><div class="workspace"><div class="main"><div class="canvas"></div>
              <aside class="sidebar"><div class="detail"><div class="summary"></div></div></aside>
            </div></div></div>""")
        run = reader_frame("run", """
            <dialog open class="run-dialog"><div class="rw-workbench"><div class="rw-main-stage">
              <section class="rw-zone-card"><div class="rw-zone-body rw-results">
                <details open><summary>Outcome</summary><div class="rw-step-text"></div></details>
              </div></section>
            </div><aside class="rw-context-rail"></aside></div></dialog>""", page="tracker")
        markup = '<!doctype html><meta charset="utf-8">' + tracker + sidebar + run + r"""
              <script>
                window.onerror = message => {document.title = 'layout=' + JSON.stringify([message])};
                window.onload = () => {
                  const word = 'выборка'.repeat(60), comment = 'Reviewer comment: /tmp/__scratch__/' + word;
                  const nested = Array.from({length:10}, (_, i) => '  '.repeat(i) + '- ' + (i === 9 ? word : 'item'));
                  const source = ['# ' + word, '', '- item', '  - **' + word + '**', '',
                    ...nested, '', '> '.repeat(10) + word, '',
                    '~~~', word, '~~~', '', 'A | B', '- | -', '1 | ' + word, '', comment].join('\n');
                  const failures = [];
                  for (const frame of document.querySelectorAll('iframe')) {
                    const doc = frame.contentDocument, host = doc.querySelector('.checkpoint-panel,.summary,.rw-step-text');
                    const reader = frame.contentWindow.RichiMarkdown.render(source, {recordedSummary:true});
                    host.append(reader);
                    for (const width of [320, 390, 768, 1280]) {
                      frame.style.width = width + 'px';
                      const check = (ok, label) => {if (!ok) failures.push([frame.id, width, label])};
                      for (let el = reader; el; el = el.parentElement) {
                        check(el.clientWidth > 0 && el.scrollWidth <= el.clientWidth + 1, el.className || 'page');
                      }
                      for (const selector of ['h1', 'li li p', '.rw-step-text']) {
                        const el = reader.querySelector(selector);
                        check(el.textContent === (selector === '.rw-step-text' ? comment : word), selector + ' text');
                        check(el.scrollWidth <= el.clientWidth + 1 && el.scrollHeight <= el.clientHeight + 1 &&
                          el.clientHeight > 30, selector + ' wrap');
                      }
                      for (const block of ['li','blockquote']) {
                        const deep = reader.querySelector((block + ' ').repeat(10) + 'p');
                        check(deep.clientWidth > 35 && deep.textContent === word, block + ' depth');
                      }
                      for (const selector of ['pre', '.st-md-table']) {
                        const el = reader.querySelector(selector);
                        el.scrollLeft = el.scrollWidth;
                        check(el.scrollLeft > 0 && el.getBoundingClientRect().right <= doc.documentElement.clientWidth + 1,
                          selector + ' scroll');
                      }
                      const reply = reader.querySelector('.rw-step-text');
                      reply.scrollIntoView({block:'end'});
                      check(reply.getBoundingClientRect().bottom <= doc.documentElement.clientHeight + 1, 'reply end');
                    }
                  }
                  document.title = 'layout=' + JSON.stringify(failures);
                };
              </script>"""
        title = self.layout_title(markup, "layout=")
        self.assertEqual(json.loads(title.split("=", 1)[1]), [])
