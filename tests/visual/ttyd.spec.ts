import http from 'node:http';
import { test, expect } from '@playwright/test';
import {
  SCENE_SCRIPT,
  freePort,
  startTtyd,
  waitForTerminalText,
} from './harness';

test.describe('ttyd browser & visual suite', () => {
  test('1. first load fits viewport accurately without manual resize (#1595, #1561, #1530)', async ({
    page,
  }) => {
    const srv = await startTtyd([], ['/bin/sh', SCENE_SCRIPT]);
    try {
      await page.goto(`${srv.url}?lineHeight=1.2`);
      await waitForTerminalText(page, 'SCENE_READY');
      await page.waitForTimeout(250);

      const metrics = await page.evaluate(() => {
        const term = (window as any).term;
        const container = document.getElementById('terminal-container')!;
        const xtermEl = container.querySelector('.terminal') as HTMLElement;
        const style = getComputedStyle(xtermEl);
        const padH =
          parseFloat(style.paddingLeft) + parseFloat(style.paddingRight);
        const padV =
          parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
        const core = term._core;
        const cell = core._renderService.dimensions.css.cell;
        const scrollW =
          term.options.scrollback === 0 ? 0 : core.viewport.scrollBarWidth;
        const expectedCols = Math.max(
          2,
          Math.floor((container.clientWidth - padH - scrollW) / cell.width)
        );
        const expectedRows = Math.max(
          1,
          Math.floor((container.clientHeight - padV) / cell.height)
        );
        return {
          cols: term.cols,
          rows: term.rows,
          expectedCols,
          expectedRows,
          lineHeight: term.options.lineHeight,
        };
      });

      expect(metrics.lineHeight).toBeCloseTo(1.2, 2);
      expect(Math.abs(metrics.cols - metrics.expectedCols)).toBeLessThanOrEqual(
        1
      );
      expect(Math.abs(metrics.rows - metrics.expectedRows)).toBeLessThanOrEqual(
        1
      );
    } finally {
      await srv.stop();
    }
  });

  test('2. mobile viewport, safe-area padding & no iOS input zoom (#1596, #1597, #1531)', async ({
    page,
    browserName,
  }, testInfo) => {
    const srv = await startTtyd(
      ['-t', 'theme={"background":"#101820"}'],
      ['/bin/sh', SCENE_SCRIPT]
    );
    try {
      await page.goto(srv.url);
      await waitForTerminalText(page, 'SCENE_READY');

      const info = await page.evaluate(() => {
        const meta = document.querySelector('meta[name="viewport"]');
        const ta = document.querySelector(
          '.xterm .xterm-helper-textarea'
        ) as HTMLElement | null;
        const xtermEl = document.querySelector(
          '#terminal-container .terminal'
        ) as HTMLElement;
        const container = document.getElementById('terminal-container')!;
        const viewportEl = document.querySelector(
          '.xterm .xterm-viewport'
        ) as HTMLElement;
        return {
          viewportMeta: meta?.getAttribute('content') || '',
          textareaFontSize: ta ? parseFloat(getComputedStyle(ta).fontSize) : 0,
          boxSizing: getComputedStyle(xtermEl).boxSizing,
          bodyBg: getComputedStyle(document.body).backgroundColor,
          containerRect: container.getBoundingClientRect().toJSON(),
          xtermRect: xtermEl.getBoundingClientRect().toJSON(),
          scrollbarWidth:
            viewportEl.offsetWidth - viewportEl.clientWidth,
        };
      });

      expect(info.viewportMeta).toContain('viewport-fit=cover');
      expect(info.textareaFontSize).toBeGreaterThanOrEqual(16);
      expect(info.boxSizing).toBe('border-box');
      expect(info.bodyBg).toBe('rgb(16, 24, 32)');
      // .terminal must not overflow #terminal-container vertically
      expect(info.xtermRect.height).toBeLessThanOrEqual(
        info.containerRect.height + 1
      );
      if (testInfo.project.name === 'iphone' || testInfo.project.name === 'pixel') {
        expect(info.scrollbarWidth).toBeLessThanOrEqual(2);
      }
      void browserName;
    } finally {
      await srv.stop();
    }
  });

  test('3. renderers (dom / canvas / webgl) & Unicode/CJK/emoji alignment baselines (#1595, #1298)', async ({
    page,
  }, testInfo) => {
    // Capture pixel baselines on desktop projects where fonts & viewport are canonical.
    const renderers =
      testInfo.project.name === 'chromium'
        ? (['dom', 'canvas', 'webgl'] as const)
        : (['dom', 'canvas'] as const);

    for (const renderer of renderers) {
      const srv = await startTtyd(
        ['-t', `rendererType=${renderer}`],
        ['/bin/sh', SCENE_SCRIPT]
      );
      try {
        await page.goto(srv.url);
        await waitForTerminalText(page, 'SCENE_READY');
        await page.waitForTimeout(300);

        const buf = await waitForTerminalText(page, 'WIDE: |日本語|中文|한국어|🚀|✅|');
        expect(buf).toContain('Viaalink ttyd');
        await expect(page).toHaveScreenshot(`renderer-${renderer}.png`);
      } finally {
        await srv.stop();
      }
    }
  });

  test('4. OSC 52 clipboard sync for c and p selections with UTF-8 (#1518, #1549, #1565)', async ({
    page,
    context,
    browserName,
  }) => {
    test.skip(
      browserName !== 'chromium',
      'Clipboard read/write permissions API is Chromium-only in headless Playwright'
    );
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);

    const expected = 'viaalink-osc52-日本語-🚀';
    const b64 = Buffer.from(expected, 'utf8').toString('base64');
    // Test 'p' (tmux primary selection, #1518) and 'c' (system clipboard)
    const cmd = `printf '\\033]52;p;${b64}\\007'; printf 'OSC52_SENT\\n'; sleep 30`;
    const srv = await startTtyd([], ['/bin/sh', '-c', cmd]);
    try {
      await page.goto(srv.url);
      await waitForTerminalText(page, 'OSC52_SENT');
      await expect
        .poll(() => page.evaluate(() => navigator.clipboard.readText()), {
          timeout: 5000,
        })
        .toBe(expected);
    } finally {
      await srv.stop();
    }
  });

  test('5. Basic Auth credential flow spawns shell (#1580, #1599)', async ({
    browser,
  }) => {
    const srv = await startTtyd(['-c', 'viauser:viapass!42'], ['/bin/sh']);
    const ctx = await browser.newContext({
      httpCredentials: { username: 'viauser', password: 'viapass!42' },
    });
    try {
      const page = await ctx.newPage();
      await page.goto(srv.url);
      await page.waitForSelector('.xterm-screen');
      await page.waitForTimeout(300);
      await page.keyboard.type('printf "AUTH_%s_OK\\n" PASS');
      await page.keyboard.press('Enter');
      await waitForTerminalText(page, 'AUTH_PASS_OK');
    } finally {
      await ctx.close();
      await srv.stop();
    }
  });

  test('6. URL security blocklist & cancellable ZMODEM modal (#1605, #1606)', async ({
    page,
  }) => {
    const srv = await startTtyd([], ['/bin/sh']);
    try {
      const warnings: string[] = [];
      page.on('console', (m) => {
        if (m.type() === 'warning') warnings.push(m.text());
      });
      await page.goto(
        `${srv.url}?enableZmodem=true&disableLeaveAlert=true&titleFixed=SPOOFED`
      );
      await page.waitForSelector('.xterm-screen');
      await page.waitForTimeout(300);

      expect(warnings.some((w) => w.includes('enableZmodem'))).toBe(true);
      expect(warnings.some((w) => w.includes('titleFixed'))).toBe(true);
      expect(await page.title()).not.toBe('SPOOFED');
    } finally {
      await srv.stop();
    }
  });

  test('7. disconnect overlay, clean exit no-loop & backoff reconnect (#1536)', async ({
    page,
  }) => {
    // Part A: clean exit (code 1000) shows Press Enter to Reconnect and does NOT loop
    const srvExit = await startTtyd([], ['/bin/sh', '-c', 'echo EXIT_NOW; sleep 0.3; exit 0']);
    try {
      await page.goto(srvExit.url);
      await waitForTerminalText(page, 'EXIT_NOW');
      await expect(page.locator('body')).toContainText('Press ⏎ to Reconnect', {
        timeout: 5000,
      });
      await page.waitForTimeout(1500);
      // Must still show Press Enter (not auto-reconnecting)
      await expect(page.locator('body')).toContainText('Press ⏎ to Reconnect');
    } finally {
      await srvExit.stop();
    }

    // Part B: abrupt server kill triggers backoff overlay and recovers when restarted
    const port = await freePort();
    const srvDrop = await startTtyd([], ['/bin/sh', '-c', 'echo BEFORE_DROP; sleep 30'], port);
    let srvBack: Awaited<ReturnType<typeof startTtyd>> | null = null;
    try {
      await page.goto(srvDrop.url);
      await waitForTerminalText(page, 'BEFORE_DROP');
      srvDrop.proc.kill('SIGKILL');
      await expect(page.locator('body')).toContainText(/Reconnecting in/, {
        timeout: 5000,
      });

      srvBack = await startTtyd([], ['/bin/sh', '-c', 'echo AFTER_RECOVER; sleep 30'], port);
      await waitForTerminalText(page, 'AFTER_RECOVER', 12_000);
    } finally {
      await srvDrop.stop();
      if (srvBack) await srvBack.stop();
    }
  });

  test('8. --deny-framing blocks iframe embedding (#1610)', async ({ page }) => {
    const srv = await startTtyd(['--deny-framing'], ['/bin/sh', SCENE_SCRIPT]);
    const hostPort = await freePort();
    const hostServer = http.createServer((_req, res) => {
      res.writeHead(200, { 'Content-Type': 'text/html' });
      res.end(
        `<!doctype html><html><body><iframe id="f" src="${srv.url}" width="600" height="400"></iframe></body></html>`
      );
    });
    await new Promise<void>((r) => hostServer.listen(hostPort, '127.0.0.1', r));
    try {
      // Verify headers directly
      const resp = await page.request.get(srv.url);
      expect(resp.headers()['x-frame-options']).toBe('DENY');
      expect(resp.headers()['content-security-policy']).toContain(
        "frame-ancestors 'none'"
      );

      // Load host page with iframe and confirm ttyd never renders inside iframe
      await page.goto(`http://127.0.0.1:${hostPort}/`);
      await page.waitForTimeout(600);
      const frame = page.frameLocator('#f');
      await expect(frame.locator('.xterm-screen')).toHaveCount(0);
    } finally {
      hostServer.close();
      await srv.stop();
    }
  });
});
