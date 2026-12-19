import assert from "node:assert/strict";
import { test, beforeEach, afterEach } from "node:test";
import { FileSystemWebService } from "@/services/ide/FileSystemWebService";
import { TerminalWebService } from "@/services/ide/TerminalWebService";

const sockets: FakeSocket[] = [];
class FakeSocket {
	static OPEN = 1;
	readyState = 0;
	sent: string[] = [];
	onmessage!: (event: { data: string }) => void;
	onclose!: (event: { code: number }) => void;
	onopen!: () => void;
	constructor() {
		sockets.push(this);
	}
	open() {
		this.readyState = 1;
		this.onopen();
	}
	close(code = 1000) {
		this.readyState = 3;
		this.onclose({ code });
	}
	send(message: string) {
		this.sent.push(message);
	}
	receive(data: unknown) {
		this.onmessage({ data: JSON.stringify(data) });
	}
}

const realSocket = globalThis.WebSocket;
beforeEach(() => {
	sockets.length = 0;
	Object.assign(globalThis, {
		location: { protocol: "https:", host: "example.invalid" },
		WebSocket: FakeSocket,
	});
});
afterEach(() => {
	Object.assign(globalThis, { WebSocket: realSocket });
	Reflect.deleteProperty(globalThis, "location");
});

for (const Service of [TerminalWebService, FileSystemWebService]) {
	test(`${Service.name} only reconnects manually after access denial`, (t) => {
		t.mock.timers.enable({ apis: ["setTimeout"] });
		const service = new Service("7", "qa");
		sockets[0].close(4403);
		t.mock.timers.tick(60000);
		assert.equal(sockets.length, 1);
		service.reconnect();
		sockets[0].close(1006);
		assert.equal(sockets.length, 2);
		service.close();
		t.mock.timers.tick(60000);
		assert.equal(sockets.length, 2);
	});
	test(`${Service.name} caps repeated short transport failures`, (t) => {
		t.mock.timers.enable({ apis: ["setTimeout"] });
		const service = new Service("7", "qa");
		for (let i = 0; i < 6; i++) {
			sockets[i].open();
			sockets[i].close(1006);
			t.mock.timers.tick(5000);
		}
		assert.equal(sockets.length, 6);
		service.close();
	});
}

test("terminal replays only the most recent size", (t) => {
	t.mock.timers.enable({ apis: ["setTimeout"] });
	const service = new TerminalWebService("7", "qa");
	service.sendResize(42, 10);
	sockets[0].open();
	service.send("pwd");
	sockets[0].close(1006);
	service.sendResize(80, 24);
	t.mock.timers.tick(1000);
	sockets[1].open();
	assert.deepEqual(sockets[1].sent, ["__RESIZE__80x24"]);
	service.close();
});
test("closing rejects unsent reads without reopening the connection", async () => {
	const files = new FileSystemWebService("7");
	const read = files.call("read", { path: "/app/x" });
	files.close();
	await assert.rejects(read, /closed/);
	await assert.rejects(files.call("read"), /Disconnected/);
	assert.equal(sockets.length, 1);
});
test("pending writes fail on disconnect and are never replayed", async (t) => {
	t.mock.timers.enable({ apis: ["setTimeout"] });
	const files = new FileSystemWebService("7");
	sockets[0].open();
	const write = files.call("write", { path: "/app/a", content: "test" });
	sockets[0].close(1006);
	await assert.rejects(write, /1006/);
	t.mock.timers.tick(1000);
	sockets[1].open();
	assert.deepEqual(sockets[1].sent, []);
	files.close();
});
test("broadcast cannot advance the revision of locally edited text", async () => {
	const files = new FileSystemWebService("7");
	const socket = sockets[0];
	const path = "/app/main.py";
	socket.open();
	const read = files.call("read", { path });
	socket.receive({ event: "ok", req_id: 1, data: { content: "old", rev: 0 } });
	await read;
	socket.receive({ event: "file_changed", path, rev: 1 });
	await assert.rejects(files.call("write", { path, content: "new" }), /changed elsewhere/);
	assert.equal(socket.sent.length, 1);
	files.close();
});
