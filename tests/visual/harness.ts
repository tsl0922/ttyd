import { spawn, type ChildProcess } from 'node:child_process';
import net from 'node:net';
import path from 'node:path';
import type { Page } from '@playwright/test';

export const TTYD_BIN =
  process.env.TTYD_BIN || path.resolve(__dirname, '../../build/ttyd');

export const SCENE_SCRIPT = path.resolve(__dirname, 'fixtures/scene.sh');

export async function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address();
      if (!addr || typeof addr === 'string') {
        reject(new Error('failed to allocate port'));
        return;
      }
      const { port } = addr;
      srv.close(() => resolve(port));
    });
  });
}

export interface RunningTtyd {
  port: number;
  url: string;
  proc: ChildProcess;
  stop: () => Promise<void>;
}

async function waitPortOpen(port: number, timeoutMs = 5000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const ok = await new Promise<boolean>((resolve) => {
      const s = net.connect(port, '127.0.0.1');
      s.once('connect', () => {
        s.destroy();
        resolve(true);
      });
      s.once('error', () => {
        s.destroy();
        resolve(false);
      });
    });
    if (ok) return;
    await new Promise((r) => setTimeout(r, 40));
  }
  throw new Error(`ttyd did not listen on 127.0.0.1:${port} within ${timeoutMs}ms`);
}

export async function startTtyd(
  extraArgs: string[],
  command: string[],
  portOverride?: number
): Promise<RunningTtyd> {
  const port = portOverride ?? (await freePort());
  const baseArgs = [
    '-p',
    String(port),
    '-i',
    '127.0.0.1',
    '-W',
    '-t',
    'cursorBlink=false',
    '-t',
    'fontFamily=DejaVu Sans Mono, Liberation Mono, monospace',
    '-t',
    'fontSize=14',
    '-t',
    'disableResizeOverlay=true',
    ...extraArgs,
    '--',
    ...command,
  ];

  const proc = spawn(TTYD_BIN, baseArgs, {
    stdio: ['ignore', 'pipe', 'pipe'],
  });

  let stderr = '';
  proc.stderr?.on('data', (d) => {
    stderr += d.toString();
  });

  try {
    await waitPortOpen(port);
  } catch (err) {
    proc.kill('SIGKILL');
    throw new Error(`${String(err)}\nstderr: ${stderr}`);
  }

  return {
    port,
    url: `http://127.0.0.1:${port}/`,
    proc,
    stop: async () => {
      if (proc.exitCode !== null) return;
      proc.kill('SIGTERM');
      await new Promise<void>((resolve) => {
        const t = setTimeout(() => {
          proc.kill('SIGKILL');
          resolve();
        }, 3000);
        proc.once('exit', () => {
          clearTimeout(t);
          resolve();
        });
      });
    },
  };
}

export async function readTerminalBuffer(page: Page): Promise<string> {
  return page.evaluate(() => {
    const term = (window as unknown as { term?: any }).term;
    if (!term?.buffer?.active) return '';
    const buf = term.buffer.active;
    const lines: string[] = [];
    for (let i = 0; i < buf.length; i++) {
      const line = buf.getLine(i);
      if (line) lines.push(line.translateToString(true));
    }
    return lines.join('\n');
  });
}

export async function waitForTerminalText(
  page: Page,
  needle: string | RegExp,
  timeoutMs = 10_000
): Promise<string> {
  const deadline = Date.now() + timeoutMs;
  let last = '';
  while (Date.now() < deadline) {
    last = await readTerminalBuffer(page);
    const matched =
      typeof needle === 'string' ? last.includes(needle) : needle.test(last);
    if (matched) return last;
    await page.waitForTimeout(80);
  }
  throw new Error(
    `Timed out waiting for ${String(needle)} in terminal buffer.\nLast buffer:\n${last}`
  );
}
