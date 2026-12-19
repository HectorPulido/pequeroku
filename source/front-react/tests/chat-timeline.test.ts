import assert from "node:assert/strict";
import { test } from "node:test";
import { ChatTimeline } from "@/lib/chatTimeline";

test("history preserves a multi-frame user message and fork index", () => {
	const chat = new ChatTimeline();
	chat.apply({ event: "start_text", role: "user", index: 4 });
	chat.apply({ event: "text", content: "hi" });
	const initial = chat.snapshot();
	chat.apply({ event: "text", content: " there" });
	chat.apply({ event: "finish_text" });
	chat.apply({ event: "start_text" });
	chat.apply({ event: "text", content: "hello" });
	const [user, reply] = chat.snapshot();
	assert.ok(user.role === "user" && initial[0].role === "user");
	assert.equal(user.memoryIndex, 4);
	assert.equal(user.content, "hi there");
	assert.equal(initial[0].content, "hi");
	assert.ok(reply.role === "assistant" && reply.parts[0].kind === "text");
	assert.equal(reply.parts[0].content, "hello");
});

test("live placeholders are suppressed and completed rows stay stable", () => {
	const chat = new ChatTimeline();
	chat.addUser("query");
	chat.apply({ event: "user_index", index: 7 });
	chat.apply({ event: "text", content: "..." });
	chat.apply({ event: "finish_text" });
	chat.apply({ event: "tool_call", name: "read" });
	const [user, start] = chat.snapshot();
	chat.apply({ event: "tool_result", name: "read", output: "contents" });
	const [same, end] = chat.snapshot();
	assert.equal(user, same);
	assert.ok(user.role === "user" && user.memoryIndex === 7);
	assert.ok(
		start.role === "assistant" &&
			start.parts[0].kind === "tool" &&
			start.parts[0].status === "running",
	);
	assert.ok(
		end.role === "assistant" && end.parts[0].kind === "tool" && end.parts[0].output === "contents",
	);
});
test("interruption settles tools and subagents, malformed todos do not crash React", () => {
	const chat = new ChatTimeline();
	chat.apply({ event: "todos", todos: [null, { content: {} }, { content: "fix" }] });
	chat.apply({ event: "subagent_started" });
	chat.apply({ event: "tool_call" });
	chat.interrupt("stopped");
	const [row] = chat.snapshot();
	assert.ok(row.role === "assistant");
	const [todos, subagent, tool] = row.parts;
	assert.ok(todos.kind === "todos" && todos.todos.length === 1);
	assert.ok(subagent.kind === "subagent" && subagent.status === "interrupted");
	assert.ok(tool.kind === "tool" && tool.status === "interrupted");
});
