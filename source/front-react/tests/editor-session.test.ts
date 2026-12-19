import assert from "node:assert/strict";
import { test } from "node:test";
import { EditorSession } from "@/lib/editorSession";
function setup() {
	const requests: Array<{
		resolve: (reply: unknown) => void;
		reject: (error: Error) => void;
		payload: Record<string, unknown>;
	}> = [];
	const session = new EditorSession({
		call: (_action, payload) =>
			new Promise((resolve, reject) => requests.push({ resolve, reject, payload })),
	});
	return { session, requests };
}
test("reversed reads cannot replace the active tab", async () => {
	const { session, requests } = setup();
	const a = session.openFile("/a");
	const b = session.openFile("/b");
	await assert.rejects(session.saveActiveFile(), /loading/);
	requests[1].resolve({ content: "B" });
	assert.equal(await b, true);
	requests[0].resolve({ content: "A" });
	assert.equal(await a, false);
	assert.equal(session.getSnapshot().editorContent, "B");
	session.select(session.getSnapshot().tabs[0].id);
	assert.equal(session.getSnapshot().editorContent, "A");
});
test("closing and reopening the same path discards the stale result", async () => {
	const { session, requests } = setup();
	const old = session.openFile("/a");
	session.close(session.getSnapshot().tabs[0].id);
	const fresh = session.openFile("/a");
	requests[1].resolve({ content: "new" });
	await fresh;
	requests[0].resolve({ content: "old" });
	await old;
	assert.equal(session.getSnapshot().editorContent, "new");
});
test("a save acknowledges the submitted text only", async () => {
	const { session, requests } = setup();
	const read = session.openFile("/a");
	requests[0].resolve({ content: "old", rev: 7 });
	await read;
	const { activeTab } = session.getSnapshot();
	session.edit(activeTab, "one");
	const saved = session.saveActiveFile();
	session.edit(activeTab, "two");
	await assert.rejects(session.saveActiveFile(), /still being saved/);
	requests[1].resolve({});
	await assert.rejects(saved, /changed while saving/);
	assert.equal(requests[1].payload.prev_rev, 7);
	assert.equal(session.getSnapshot().editorContent, "two");
	assert.equal(session.getSnapshot().tabs[0].isDirty, true);
	session.edit(activeTab, "one");
	assert.equal(session.getSnapshot().tabs[0].isDirty, false);
});
test("unreadable files cannot become empty editable tabs", async () => {
	const { session, requests } = setup();
	const read = session.openFile("/missing");
	requests[0].resolve({ found: false, content: "" });
	await assert.rejects(read, /Unable to read/);
	assert.equal(session.getSnapshot().tabs.length, 0);
});
