import { bind } from 'decko';
import type { IDisposable, ITerminalOptions } from '@xterm/xterm';
import { Terminal } from '@xterm/xterm';
import { CanvasAddon } from '@xterm/addon-canvas';
import { ClipboardAddon, type ClipboardSelectionType, type IClipboardProvider } from '@xterm/addon-clipboard';
import { WebglAddon } from '@xterm/addon-webgl';
import { FitAddon } from '@xterm/addon-fit';
import { WebLinksAddon } from '@xterm/addon-web-links';
import { ImageAddon } from '@xterm/addon-image';
import { Unicode11Addon } from '@xterm/addon-unicode11';
import { OverlayAddon } from './addons/overlay';
import { ZmodemAddon } from './addons/zmodem';

import '@xterm/xterm/css/xterm.css';

interface TtydTerminal extends Terminal {
    fit(): void;
}

declare global {
    interface Window {
        term: TtydTerminal;
    }
}

enum Command {
    // server side
    OUTPUT = '0',
    SET_WINDOW_TITLE = '1',
    SET_PREFERENCES = '2',

    // client side
    INPUT = '0',
    RESIZE_TERMINAL = '1',
    PAUSE = '2',
    RESUME = '3',
}
type Preferences = ITerminalOptions & ClientOptions;

export type RendererType = 'dom' | 'canvas' | 'webgl';

export interface ClientOptions {
    rendererType: RendererType;
    disableLeaveAlert: boolean;
    disableResizeOverlay: boolean;
    enableZmodem: boolean;
    enableTrzsz: boolean;
    enableSixel: boolean;
    titleFixed?: string;
    isWindows: boolean;
    trzszDragInitTimeout: number;
    unicodeVersion: string;
    closeOnDisconnect: boolean;
}

export interface FlowControl {
    limit: number;
    highWater: number;
    lowWater: number;
}

export interface XtermOptions {
    wsUrl: string;
    tokenUrl: string;
    flowControl: FlowControl;
    clientOptions: ClientOptions;
    termOptions: ITerminalOptions;
}

function toDisposable(f: () => void): IDisposable {
    return { dispose: f };
}

function addEventListener(target: EventTarget, type: string, listener: EventListener): IDisposable {
    target.addEventListener(type, listener);
    return toDisposable(() => target.removeEventListener(type, listener));
}

// Copy text using the modern Clipboard API when available, falling back to
// an offscreen textarea + execCommand('copy') for insecure HTTP origins or
// async OSC 52 sequences arriving outside a user-gesture window.
async function copyTextToClipboard(text: string): Promise<boolean> {
    if (navigator.clipboard?.writeText) {
        try {
            await navigator.clipboard.writeText(text);
            return true;
        } catch {
            // Fall through to execCommand fallback below.
        }
    }
    const prevActive = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const ta = document.createElement('textarea');
    try {
        ta.value = text;
        ta.setAttribute('readonly', '');
        ta.style.cssText = 'position:fixed;top:-9999px;left:-9999px;opacity:0';
        document.body.appendChild(ta);
        ta.select();
        return document.execCommand('copy');
    } catch {
        return false;
    } finally {
        ta.remove();
        prevActive?.focus({ preventScroll: true });
    }
}

// Custom clipboard provider that accepts all OSC 52 write selection types ('c', 'p',
// etc. — tmux defaults to 'p') while relying on @xterm/addon-clipboard's proper
// UTF-8 Base64 decoding. Remote clipboard reads (OSC 52 ? queries) are denied
// to prevent untrusted terminal output from exfiltrating the local clipboard.
class TtydClipboardProvider implements IClipboardProvider {
    constructor(private _overlayAddon: OverlayAddon) {}

    async readText(
        // eslint-disable-next-line @typescript-eslint/no-unused-vars
        _selection: ClipboardSelectionType
    ): Promise<string> {
        return '';
    }

    async writeText(
        // eslint-disable-next-line @typescript-eslint/no-unused-vars
        _selection: ClipboardSelectionType,
        text: string
    ): Promise<void> {
        if (await copyTextToClipboard(text)) {
            this._overlayAddon.showOverlay('\u2702', 200);
        }
    }
}

// A link must not be able to enable file transfer, suppress the leave-page
// warning or spoof the title. These stay under the server operator's control
// (client options from -t are still honoured).
const URL_BLOCKED_OPTIONS = new Set([
    'enableZmodem',
    'enableTrzsz',
    'enableSixel',
    'disableLeaveAlert',
    'disableReconnect',
    'closeOnDisconnect',
    'titleFixed',
]);

// Close codes that should NOT trigger automatic backoff reconnect:
// 1000: normal exit (e.g. user typed `exit`), 1008: policy/auth rejection,
// 1009: message too large.
const NO_AUTO_RECONNECT_CODES = new Set([1000, 1008, 1009]);

export class Xterm {
    private disposables: IDisposable[] = [];
    private lifecycleDisposables: IDisposable[] = [];
    private textEncoder = new TextEncoder();
    private textDecoder = new TextDecoder();
    private written = 0;
    private pending = 0;

    private terminal: Terminal;
    private fitAddon = new FitAddon();
    private overlayAddon = new OverlayAddon();
    // @ts-expect-error: addon .d.ts declares (provider?) but runtime constructor is (base64, provider)
    private clipboardAddon = new ClipboardAddon(undefined, new TtydClipboardProvider(this.overlayAddon));
    private webLinksAddon = new WebLinksAddon();
    private webglAddon?: WebglAddon;
    private canvasAddon?: CanvasAddon;
    private zmodemAddon?: ZmodemAddon;

    private socket?: WebSocket;
    private token: string;
    private opened = false;
    private title?: string;
    private titleFixed?: string;
    private resizeOverlay = true;
    private reconnect = true;
    private closeOnDisconnect = false;
    private parent?: HTMLElement;

    private reconnectDelay = 1000;
    private readonly reconnectMaxDelay = 30000;
    private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    private visibilityHandlerInstalled = false;

    private writeFunc = (data: ArrayBuffer) => this.writeData(new Uint8Array(data));

    constructor(
        private options: XtermOptions,
        private sendCb: () => void
    ) {}

    dispose() {
        for (const d of this.disposables) {
            d.dispose();
        }
        this.disposables.length = 0;
    }

    destroy() {
        this.dispose();
        if (this.reconnectTimer !== null) {
            clearTimeout(this.reconnectTimer);
            this.reconnectTimer = null;
        }
        for (const d of this.lifecycleDisposables) {
            d.dispose();
        }
        this.lifecycleDisposables.length = 0;
        this.visibilityHandlerInstalled = false;
    }

    @bind
    private register<T extends IDisposable>(d: T): T {
        this.disposables.push(d);
        return d;
    }

    @bind
    public sendFile(files: FileList) {
        this.zmodemAddon?.sendFile(files);
    }

    @bind
    public cancelZmodem() {
        this.zmodemAddon?.cancel();
    }

    @bind
    public async refreshToken() {
        try {
            const resp = await fetch(this.options.tokenUrl);
            if (resp.ok) {
                const json = await resp.json();
                this.token = json.token;
            }
        } catch (e) {
            console.error(`[ttyd] fetch ${this.options.tokenUrl}: `, e);
        }
    }

    @bind
    private onWindowUnload(event: BeforeUnloadEvent) {
        event.preventDefault();
        if (this.socket?.readyState === WebSocket.OPEN) {
            const message = 'Close terminal? this will also terminate the command.';
            event.returnValue = message;
            return message;
        }
        return undefined;
    }

    @bind
    public open(parent: HTMLElement) {
        this.parent = parent;
        this.terminal = new Terminal(this.options.termOptions);
        const { terminal, fitAddon, overlayAddon, webLinksAddon } = this;
        window.term = terminal as TtydTerminal;
        window.term.fit = () => {
            this.fitAddon.fit();
        };

        terminal.loadAddon(fitAddon);
        terminal.loadAddon(overlayAddon);
        terminal.loadAddon(this.clipboardAddon);
        terminal.loadAddon(webLinksAddon);

        terminal.open(parent);
        this.syncPageBackground();
        this.syncViewport();
        fitAddon.fit();

        // Suppress the browser context menu while a terminal app has mouse
        // tracking enabled (e.g. tmux/vim/htop). Shift+right-click bypasses
        // suppression to open the browser's native menu.
        if (terminal.element) {
            const el = terminal.element;
            const onContextMenu = (e: MouseEvent) => {
                if (e.shiftKey) return;
                if (terminal.modes.mouseTrackingMode !== 'none') {
                    e.preventDefault();
                }
            };
            el.addEventListener('contextmenu', onContextMenu, { capture: true });
            this.lifecycleDisposables.push({
                dispose: () => el.removeEventListener('contextmenu', onContextMenu, { capture: true }),
            });
        }
    }

    @bind
    private syncPageBackground() {
        const themeBackground = this.terminal?.options.theme?.background;
        const color = typeof themeBackground === 'string' && themeBackground !== '' ? themeBackground : '#2b2b2b';
        document.documentElement.style.backgroundColor = color;
        document.body.style.backgroundColor = color;
    }

    @bind
    private syncViewport() {
        if (!this.parent) return;
        const viewport = window.visualViewport;
        if (viewport) {
            // Ignore pinch-zoom gestures so we only resize for soft keyboard / orientation changes.
            if (Math.abs(viewport.scale - 1) > 0.01) return;
            const offsetTop = Math.max(0, Math.round(viewport.offsetTop));
            this.parent.style.height = `${Math.round(viewport.height)}px`;
            this.parent.style.top = `${offsetTop}px`;
        } else {
            this.parent.style.height = '';
            this.parent.style.top = '';
        }
    }

    @bind
    private initListeners() {
        const { terminal, fitAddon, overlayAddon, register, sendData } = this;
        register(
            terminal.onTitleChange(data => {
                if (data && data !== '' && !this.titleFixed) {
                    document.title = data + ' | ' + this.title;
                }
            })
        );
        register(terminal.onData(data => sendData(data)));
        register(terminal.onBinary(data => sendData(Uint8Array.from(data, v => v.charCodeAt(0)))));
        register(
            terminal.onResize(({ cols, rows }) => {
                const msg = JSON.stringify({ columns: cols, rows: rows });
                this.socket?.send(this.textEncoder.encode(Command.RESIZE_TERMINAL + msg));
                if (this.resizeOverlay) overlayAddon.showOverlay(`${cols}x${rows}`, 300);
            })
        );
        register(
            terminal.onSelectionChange(() => {
                const selection = this.terminal.getSelection();
                if (selection === '') return;
                void copyTextToClipboard(selection).then(ok => {
                    if (ok) this.overlayAddon?.showOverlay('\u2702', 200);
                });
            })
        );
        register(
            addEventListener(window, 'resize', () => {
                this.syncViewport();
                fitAddon.fit();
            })
        );
        if (window.visualViewport) {
            register(
                addEventListener(window.visualViewport, 'resize', () => {
                    this.syncViewport();
                    fitAddon.fit();
                })
            );
            register(
                addEventListener(window.visualViewport, 'scroll', () => {
                    this.syncViewport();
                })
            );
        }
        register(addEventListener(window, 'beforeunload', this.onWindowUnload));
    }

    @bind
    public writeData(data: string | Uint8Array) {
        const { terminal, textEncoder } = this;
        const { limit, highWater, lowWater } = this.options.flowControl;

        this.written += data.length;
        if (this.written > limit) {
            terminal.write(data, () => {
                this.pending = Math.max(this.pending - 1, 0);
                if (this.pending < lowWater) {
                    this.socket?.send(textEncoder.encode(Command.RESUME));
                }
            });
            this.pending++;
            this.written = 0;
            if (this.pending > highWater) {
                this.socket?.send(textEncoder.encode(Command.PAUSE));
            }
        } else {
            terminal.write(data);
        }
    }

    @bind
    public sendData(data: string | Uint8Array) {
        const { socket, textEncoder } = this;
        if (socket?.readyState !== WebSocket.OPEN) return;

        if (typeof data === 'string') {
            const payload = new Uint8Array(data.length * 3 + 1);
            payload[0] = Command.INPUT.charCodeAt(0);
            const stats = textEncoder.encodeInto(data, payload.subarray(1));
            socket.send(payload.subarray(0, (stats.written as number) + 1));
        } else {
            const payload = new Uint8Array(data.length + 1);
            payload[0] = Command.INPUT.charCodeAt(0);
            payload.set(data, 1);
            socket.send(payload);
        }
    }

    @bind
    public connect() {
        this.socket = new WebSocket(this.options.wsUrl, ['tty']);
        const { socket, register } = this;

        socket.binaryType = 'arraybuffer';
        register(addEventListener(socket, 'open', this.onSocketOpen));
        register(addEventListener(socket, 'message', this.onSocketData as EventListener));
        register(addEventListener(socket, 'close', this.onSocketClose as EventListener));
        register(addEventListener(socket, 'error', () => console.log('[ttyd] websocket error (will retry on close)')));
        this.installVisibilityHandler();
    }

    @bind
    private installVisibilityHandler() {
        if (this.visibilityHandlerInstalled) return;
        this.visibilityHandlerInstalled = true;
        // Keep listener on lifecycleDisposables (not per-socket disposables)
        // so returning to a sleeping tab while awaiting a backoff timer works.
        this.lifecycleDisposables.push(
            addEventListener(document, 'visibilitychange', () => {
                if (document.visibilityState !== 'visible') return;
                const state = this.socket?.readyState;
                const socketDown = state === undefined || state === WebSocket.CLOSED || state === WebSocket.CLOSING;
                if (!socketDown || !this.reconnect || this.reconnectTimer === null) return;
                console.log('[ttyd] tab visible + reconnect pending -> immediate reconnect');
                clearTimeout(this.reconnectTimer);
                this.reconnectTimer = null;
                this.reconnectDelay = 1000;
                this.overlayAddon.showOverlay('Reconnecting...');
                this.refreshToken().then(this.connect);
            })
        );
    }

    @bind
    private onSocketOpen() {
        console.log('[ttyd] websocket connection opened');

        const { textEncoder, terminal, overlayAddon } = this;
        const msg = JSON.stringify({ AuthToken: this.token, columns: terminal.cols, rows: terminal.rows });
        this.socket?.send(textEncoder.encode(msg));

        if (this.opened) {
            terminal.reset();
            terminal.options.disableStdin = false;
            overlayAddon.showOverlay('Reconnected', 300);
        } else {
            this.opened = true;
        }

        this.reconnectDelay = 1000;
        if (this.reconnectTimer !== null) {
            clearTimeout(this.reconnectTimer);
            this.reconnectTimer = null;
        }
        this.initListeners();
        terminal.focus();
    }

    @bind
    private onSocketClose(event: CloseEvent) {
        console.log(`[ttyd] websocket connection closed with code: ${event.code}`);

        const { refreshToken, connect, overlayAddon } = this;
        overlayAddon.showOverlay('Connection Closed');
        this.dispose();

        if (!NO_AUTO_RECONNECT_CODES.has(event.code) && this.reconnect) {
            this.scheduleReconnect();
        } else if (this.closeOnDisconnect) {
            window.close();
        } else {
            const { terminal } = this;
            const keyDispose = terminal.onKey(e => {
                const domEvent = e.domEvent;
                if (domEvent.key === 'Enter') {
                    keyDispose.dispose();
                    overlayAddon.showOverlay('Reconnecting...');
                    refreshToken().then(connect);
                }
            });
            overlayAddon.showOverlay('Press ⏎ to Reconnect');
        }
    }

    @bind
    private scheduleReconnect() {
        if (this.reconnectTimer !== null) return;
        const delay = this.reconnectDelay;
        const seconds = Math.round(delay / 100) / 10;
        this.overlayAddon.showOverlay(`Reconnecting in ${seconds}s...`, Math.min(delay, 2000));
        console.log(`[ttyd] scheduling reconnect in ${delay}ms`);
        this.reconnectTimer = setTimeout(() => {
            this.reconnectTimer = null;
            this.reconnectDelay = Math.min(this.reconnectDelay * 2, this.reconnectMaxDelay);
            this.overlayAddon.showOverlay('Reconnecting...');
            this.refreshToken().then(this.connect);
        }, delay);
    }

    @bind
    private parseOptsFromUrlQuery(query: string): Preferences {
        const { terminal } = this;
        const { clientOptions } = this.options;
        const prefs = {} as Preferences;
        const queryObj = Array.from(new URLSearchParams(query) as unknown as Iterable<[string, string]>);

        for (const [k, queryVal] of queryObj) {
            if (URL_BLOCKED_OPTIONS.has(k)) {
                console.warn(`[ttyd] ignoring client option from URL: ${k}`);
                continue;
            }
            let v = clientOptions[k];
            if (v === undefined) v = terminal.options[k];
            switch (typeof v) {
                case 'boolean':
                    prefs[k] = queryVal === 'true' || queryVal === '1';
                    break;
                case 'number': {
                    const parsed = Number.parseFloat(queryVal);
                    prefs[k] = Number.isNaN(parsed) ? queryVal : parsed;
                    break;
                }
                case 'bigint':
                    prefs[k] = Number.parseInt(queryVal, 10);
                    break;
                case 'string':
                    // The DOM renderer writes fontFamily into a <style>
                    // block; keep CSS metacharacters out of URL values.
                    if (k === 'fontFamily' && /[;{}<>\\]/.test(queryVal)) {
                        console.warn('[ttyd] ignoring invalid fontFamily from URL');
                        break;
                    }
                    prefs[k] = queryVal;
                    break;
                case 'object':
                    prefs[k] = JSON.parse(queryVal);
                    break;
                default:
                    console.warn(`[ttyd] maybe unknown option: ${k}=${queryVal}, treating as string`);
                    prefs[k] = queryVal;
                    break;
            }
        }

        return prefs;
    }

    @bind
    private onSocketData(event: MessageEvent) {
        const { textDecoder } = this;
        const rawData = event.data as ArrayBuffer;
        const cmd = String.fromCharCode(new Uint8Array(rawData)[0]);
        const data = rawData.slice(1);

        switch (cmd) {
            case Command.OUTPUT:
                this.writeFunc(data);
                break;
            case Command.SET_WINDOW_TITLE:
                this.title = textDecoder.decode(data);
                document.title = this.title;
                break;
            case Command.SET_PREFERENCES:
                this.applyPreferences({
                    ...this.options.clientOptions,
                    ...JSON.parse(textDecoder.decode(data)),
                    ...this.parseOptsFromUrlQuery(window.location.search),
                } as Preferences);
                break;
            default:
                console.warn(`[ttyd] unknown command: ${cmd}`);
                break;
        }
    }

    @bind
    private applyPreferences(prefs: Preferences) {
        const { terminal, fitAddon, register } = this;
        if (prefs.enableZmodem || prefs.enableTrzsz) {
            this.zmodemAddon = new ZmodemAddon({
                zmodem: prefs.enableZmodem,
                trzsz: prefs.enableTrzsz,
                windows: prefs.isWindows,
                trzszDragInitTimeout: prefs.trzszDragInitTimeout,
                onSend: this.sendCb,
                sender: this.sendData,
                writer: this.writeData,
            });
            this.writeFunc = data => this.zmodemAddon?.consume(data);
            terminal.loadAddon(register(this.zmodemAddon));
        }

        for (const [key, value] of Object.entries(prefs)) {
            switch (key) {
                case 'rendererType':
                    this.setRendererType(value);
                    break;
                case 'disableLeaveAlert':
                    if (value) {
                        window.removeEventListener('beforeunload', this.onWindowUnload);
                        console.log('[ttyd] Leave site alert disabled');
                    }
                    break;
                case 'disableResizeOverlay':
                    if (value) {
                        console.log('[ttyd] Resize overlay disabled');
                        this.resizeOverlay = false;
                    }
                    break;
                case 'disableReconnect':
                    if (value) {
                        console.log('[ttyd] Reconnect disabled');
                        this.reconnect = false;
                    }
                    break;
                case 'enableZmodem':
                    if (value) console.log('[ttyd] Zmodem enabled');
                    break;
                case 'enableTrzsz':
                    if (value) console.log('[ttyd] trzsz enabled');
                    break;
                case 'trzszDragInitTimeout':
                    if (value) console.log(`[ttyd] trzsz drag init timeout: ${value}`);
                    break;
                case 'enableSixel':
                    if (value) {
                        terminal.loadAddon(register(new ImageAddon()));
                        console.log('[ttyd] Sixel enabled');
                    }
                    break;
                case 'closeOnDisconnect':
                    if (value) {
                        console.log('[ttyd] close on disconnect enabled (Reconnect disabled)');
                        this.closeOnDisconnect = true;
                        this.reconnect = false;
                    }
                    break;
                case 'titleFixed':
                    if (!value || value === '') return;
                    console.log(`[ttyd] setting fixed title: ${value}`);
                    this.titleFixed = value;
                    document.title = value;
                    break;
                case 'isWindows':
                    if (value) console.log('[ttyd] is windows');
                    break;
                case 'unicodeVersion':
                    switch (value) {
                        case 6:
                        case '6':
                            console.log('[ttyd] setting Unicode version: 6');
                            break;
                        case 11:
                        case '11':
                        default:
                            console.log('[ttyd] setting Unicode version: 11');
                            terminal.loadAddon(new Unicode11Addon());
                            terminal.unicode.activeVersion = '11';
                            break;
                    }
                    break;
                default:
                    console.log(`[ttyd] option: ${key}=${JSON.stringify(value)}`);
                    if (terminal.options[key] instanceof Object) {
                        terminal.options[key] = Object.assign({}, terminal.options[key], value);
                    } else {
                        terminal.options[key] = value;
                    }
                    break;
            }
        }
        this.syncPageBackground();
        // Refit once after preferences (fonts, lineHeight, letterSpacing,
        // rendererType) settle so the initial viewport fills the container.
        fitAddon.fit();
    }

    @bind
    private setRendererType(value: RendererType) {
        const { terminal } = this;
        const disposeCanvasRenderer = () => {
            try {
                this.canvasAddon?.dispose();
            } catch {
                // ignore
            }
            this.canvasAddon = undefined;
        };
        const disposeWebglRenderer = () => {
            try {
                this.webglAddon?.dispose();
            } catch {
                // ignore
            }
            this.webglAddon = undefined;
        };
        const enableCanvasRenderer = () => {
            if (this.canvasAddon) return;
            this.canvasAddon = new CanvasAddon();
            disposeWebglRenderer();
            try {
                this.terminal.loadAddon(this.canvasAddon);
                console.log('[ttyd] canvas renderer loaded');
            } catch (e) {
                console.log('[ttyd] canvas renderer could not be loaded, falling back to dom renderer', e);
                disposeCanvasRenderer();
            }
        };
        const enableWebglRenderer = () => {
            if (this.webglAddon) return;
            this.webglAddon = new WebglAddon();
            disposeCanvasRenderer();
            try {
                this.webglAddon.onContextLoss(() => {
                    this.webglAddon?.dispose();
                });
                terminal.loadAddon(this.webglAddon);
                console.log('[ttyd] WebGL renderer loaded');
            } catch (e) {
                console.log('[ttyd] WebGL renderer could not be loaded, falling back to canvas renderer', e);
                disposeWebglRenderer();
                enableCanvasRenderer();
            }
        };

        switch (value) {
            case 'canvas':
                enableCanvasRenderer();
                break;
            case 'webgl':
                enableWebglRenderer();
                break;
            case 'dom':
                disposeWebglRenderer();
                disposeCanvasRenderer();
                console.log('[ttyd] dom renderer loaded');
                break;
            default:
                break;
        }

        // The new renderer may measure character cells differently from the one the
        // terminal was fitted with, so fit again once it has drawn; otherwise the
        // terminal keeps too few (or too many) columns until the window is resized.
        const disposable = terminal.onRender(() => {
            disposable.dispose();
            this.fitAddon.fit();
        });
    }
}
