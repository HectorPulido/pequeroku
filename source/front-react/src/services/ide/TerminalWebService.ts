import { USE_MOCKS } from "@/config";
import { MockTerminalWebService } from "@/mocks/terminal";
import { SocketConnection } from "./SocketConnection";

export class TerminalWebService {
	private readonly connection: SocketConnection;
	private messageHandler: ((event: MessageEvent) => void) | null = null;
	private lastResize: string | null = null;

	constructor(containerId: string, sid: string) {
		const proto = location.protocol === "https:" ? "wss" : "ws";
		this.connection = new SocketConnection(
			`${proto}://${location.host}/ws/containers/${containerId}/?sid=${encodeURIComponent(sid)}`,
			{
				binary: true,
				opened: () => {
					if (this.lastResize) this.connection.send(this.lastResize);
				},
				message: (event) => this.messageHandler?.(event),
			},
		);
	}
	send(payload: string | ArrayBuffer) {
		return this.connection.send(payload);
	}
	waitOpen() {
		return this.connection.waitOpen(5000);
	}
	// Propagate the xterm geometry to the upstream PTY so TUIs (vim, htop, less)
	// and line wrapping match the visible terminal. The backend parses the
	// "__RESIZE__<cols>x<rows>" control frame and calls chan.resize_pty.
	public sendResize(cols: number, rows: number) {
		if (!Number.isFinite(cols) || !Number.isFinite(rows) || cols <= 0 || rows <= 0) {
			return;
		}
		const frame = `__RESIZE__${Math.floor(cols)}x${Math.floor(rows)}`;
		if (this.lastResize === frame) {
			return;
		}
		this.lastResize = frame;
		this.connection.send(frame);
	}
	close() {
		this.messageHandler = null;
		this.connection.close();
	}
	onMessage(callback: (event: MessageEvent) => void) {
		this.messageHandler = callback;
	}
	isConnected() {
		return this.connection.isOpen();
	}
	hasConnection() {
		return this.connection.hasSocket();
	}
	reconnect() {
		this.connection.reconnect();
	}
}

const TerminalServiceExport = USE_MOCKS ? MockTerminalWebService : TerminalWebService;

export default TerminalServiceExport;
