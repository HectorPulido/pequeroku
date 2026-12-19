// Retry only transport failures. A successful handshake alone doesn't mean a
// session is stable (the server can accept the socket and immediately deny it).
const transient = new Set([1001, 1005, 1006, 1011, 1012, 1013, 1014]);
const maxRetries = 5;

interface Handlers {
	opened?: () => void;
	message: (event: MessageEvent) => void;
	closed?: (error: Error) => void;
	binary?: boolean;
}

export class SocketConnection {
	private socket: WebSocket | null = null;
	private retry: ReturnType<typeof setTimeout> | null = null;
	private attempts = 0;
	private stopped = false;
	private waiters = new Set<(error?: Error) => void>();

	private readonly url: string;
	private readonly handlers: Handlers;
	constructor(url: string, handlers: Handlers) {
		this.url = url;
		this.handlers = handlers;
		this.open();
	}

	private open() {
		if (this.stopped || this.socket) return;
		const socket = new WebSocket(this.url);
		this.socket = socket;
		let openedAt: number | undefined;
		if (this.handlers.binary) socket.binaryType = "arraybuffer";
		socket.onopen = () => {
			if (this.socket !== socket) return;
			openedAt = Date.now();
			this.handlers.opened?.();
			this.settle();
		};
		socket.onmessage = (event) => {
			if (this.socket === socket) this.handlers.message(event);
		};
		socket.onclose = ({ code }) => {
			if (this.socket !== socket) return;
			this.socket = null;
			if (openedAt !== undefined && Date.now() - openedAt >= 10000) this.attempts = 0;
			const error = new Error(`Connection closed (${code}).`);
			if (transient.has(code) && this.attempts < maxRetries) {
				const delay = Math.min(1000 * 2 ** this.attempts++, 5000);
				this.retry = setTimeout(() => {
					this.retry = null;
					this.open();
				}, delay);
			} else {
				this.stopped = true;
				this.settle(error);
			}
			this.handlers.closed?.(error);
		};
	}

	private settle(error?: Error) {
		for (const done of this.waiters) done(error);
		this.waiters.clear();
	}

	waitOpen(ms: number): Promise<void> {
		if (this.isOpen()) return Promise.resolve();
		if (this.stopped) return Promise.reject(new Error("Disconnected. Reconnect to retry."));
		return new Promise((resolve, reject) => {
			const finish = (error?: Error) => {
				clearTimeout(timer);
				this.waiters.delete(finish);
				if (error) reject(error);
				else resolve();
			};
			const timer = setTimeout(() => finish(new Error("Connection timed out.")), ms);
			this.waiters.add(finish);
		});
	}

	isOpen() {
		return this.socket?.readyState === WebSocket.OPEN;
	}
	hasSocket() {
		return this.socket !== null;
	}
	send(data: string | ArrayBuffer) {
		if (!this.socket || !this.isOpen()) return false;
		this.socket.send(data);
		return true;
	}

	reconnect() {
		if (this.socket) return;
		this.stopped = false;
		this.attempts = 0;
		this.clearRetry();
		this.open();
	}

	private clearRetry() {
		if (this.retry !== null) clearTimeout(this.retry);
		this.retry = null;
	}

	close() {
		this.stopped = true;
		this.clearRetry();
		const socket = this.socket;
		this.socket = null;
		this.settle(new Error("Connection closed."));
		socket?.close();
	}
}
