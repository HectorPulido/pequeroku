export type Role = "user" | "assistant";
export type ConnectionState = "idle" | "connecting" | "connected" | "error";

export type TextPart = { kind: "text"; id: string; content: string };
export type ToolPart = {
	kind: "tool";
	id: string;
	name: string;
	command?: string;
	args?: unknown;
	output?: string;
	status: "running" | "done" | "interrupted";
};
export type TodosPart = {
	kind: "todos";
	id: string;
	todos: { content: string; status: string }[];
};
export type SubagentPart = {
	kind: "subagent";
	id: string;
	agentType: string;
	status: "started" | "finished" | "interrupted";
	prompt?: string;
};
export type NotePart = { kind: "info" | "error"; id: string; message: string };
export type AssistantPart = TextPart | ToolPart | TodosPart | SubagentPart | NotePart;

export type UserMessage = {
	id: string;
	role: "user";
	content: string;
	// Position of this message in the backend's stored OpenAI memory, supplied by
	// the server (history replay or the `user_index` event). Used to fork the
	// conversation at this exact point — the client never computes it.
	memoryIndex?: number;
	interrupted?: boolean;
};
export type AssistantMessage = { id: string; role: "assistant"; parts: AssistantPart[] };
export type ChatMessage = UserMessage | AssistantMessage;

const genId = (): string => {
	if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
		return crypto.randomUUID();
	}
	return `id-${Date.now()}-${Math.floor(Math.random() * 1e9)}`;
};

const asText = (value: unknown): string => {
	if (typeof value === "string") return value;
	try {
		return JSON.stringify(value, null, 2) ?? "";
	} catch {
		return String(value);
	}
};

// Drop the backend's transient "thinking" placeholders and the redundant
// "Using <tool>..." notices — tool activity is rendered from the structured
// `tool_call`/`tool_result` events instead.
const isDisposableText = (content: string): boolean => {
	const trimmed = content.trim();
	return trimmed === "" || trimmed === "..." || /^Using\s.+\.\.\.$/.test(trimmed);
};

type Frame = Record<string, unknown>;

// The VM history and live socket use the same renderer. Only publish copies
// of changed rows, keeping earlier snapshots safe for React and memoization.
export class ChatTimeline {
	private rows: ChatMessage[] = [];
	private committed: ChatMessage[] = [];
	private dirty = new Set<number>();
	private userText = false;
	private text: TextPart | null = null;
	private lastUser = -1;

	snapshot() {
		if (this.dirty.size) {
			const next = this.committed.slice();
			for (const i of this.dirty) {
				const row = this.rows[i];
				next[i] =
					row.role === "user"
						? { ...row }
						: { ...row, parts: row.parts.map((part) => ({ ...part })) };
			}
			this.committed = next;
			this.dirty.clear();
		}
		return this.committed;
	}

	addUser(content: string, index?: number) {
		this.finishText();
		this.lastUser = this.rows.length;
		this.dirty.add(this.lastUser);
		this.rows.push({ id: genId(), role: "user", content, memoryIndex: index });
	}

	private assistant() {
		const row = this.rows.at(-1);
		if (row?.role === "assistant") {
			this.dirty.add(this.rows.length - 1);
			return row;
		}
		const created: AssistantMessage = { role: "assistant", id: genId(), parts: [] };
		this.dirty.add(this.rows.length);
		this.rows.push(created);
		return created;
	}

	private finishText() {
		if (this.text && isDisposableText(this.text.content)) {
			const row = this.assistant();
			row.parts = row.parts.filter((p) => p !== this.text);
		}
		this.text = null;
		this.userText = false;
	}

	interrupt(message: string) {
		const user = this.rows[this.lastUser];
		if (user?.role === "user") {
			user.interrupted = true;
			this.dirty.add(this.lastUser);
		}
		this.finishText();
		const row = this.assistant();
		for (const part of row.parts) {
			if (part.kind === "tool" && part.status === "running") part.status = "interrupted";
			if (part.kind === "subagent" && part.status === "started") part.status = "interrupted";
		}
		row.parts.push({ kind: "info", id: genId(), message });
	}

	apply(frame: Frame) {
		switch (frame.event) {
			case "user_index": {
				const user = this.rows[this.lastUser];
				if (user?.role === "user" && typeof frame.index === "number") {
					user.memoryIndex = frame.index;
					this.dirty.add(this.lastUser);
				}
				break;
			}
			case "start_text":
				this.finishText();
				if (frame.role === "user") {
					this.addUser("", typeof frame.index === "number" ? frame.index : undefined);
					this.userText = true;
				}
				break;
			case "text": {
				if (typeof frame.content !== "string" || !frame.content) return;
				const last = this.rows.at(-1);
				if (this.userText && last?.role === "user") {
					this.dirty.add(this.lastUser);
					last.content += frame.content;
					return;
				}
				const assistant = this.assistant();
				if (!this.text) {
					this.text = { kind: "text", id: genId(), content: "" };
					assistant.parts.push(this.text);
				}
				this.text.content += frame.content;
				break;
			}
			case "finish_text":
				this.finishText();
				break;
			case "tool_call":
				this.finishText();
				this.assistant().parts.push({
					kind: "tool",
					id: genId(),
					name: typeof frame.name === "string" ? frame.name : "tool",
					command: typeof frame.command === "string" ? frame.command : undefined,
					args: frame.args,
					status: "running",
				});
				break;
			case "tool_result": {
				const name = typeof frame.name === "string" ? frame.name : "tool";
				const parts = this.assistant().parts;
				const output = asText(frame.output);
				for (let i = parts.length - 1; i >= 0; i--) {
					const p = parts[i];
					if (p.kind === "tool" && p.name === name && p.status === "running") {
						p.status = "done";
						p.output = output;
						return;
					}
				}
				parts.push({ kind: "tool", id: genId(), name, output, status: "done" });
				break;
			}
			case "todos": {
				const parts = this.assistant().parts;
				const todos = Array.isArray(frame.todos)
					? frame.todos.flatMap((t) =>
							typeof t?.content === "string"
								? [
										{
											content: t.content,
											status: typeof t.status === "string" ? t.status : "pending",
										},
									]
								: [],
						)
					: [];
				const existing = parts.find((p) => p.kind === "todos");
				if (existing) existing.todos = todos;
				else parts.push({ kind: "todos", id: genId(), todos });
				break;
			}
			case "subagent_started":
			case "subagent_finished": {
				const parts = this.assistant().parts;
				const agentType = typeof frame.agent_type === "string" ? frame.agent_type : "agent";
				const finished = frame.event === "subagent_finished";
				if (finished) {
					for (let i = parts.length - 1; i >= 0; i--) {
						const p = parts[i];
						if (p.kind === "subagent" && p.agentType === agentType && p.status === "started") {
							p.status = "finished";
							return;
						}
					}
				}
				parts.push({
					kind: "subagent",
					id: genId(),
					agentType,
					status: finished ? "finished" : "started",
					prompt: typeof frame.prompt === "string" ? frame.prompt : undefined,
				});
				break;
			}
			case "error":
			case "info":
				if (typeof frame.message === "string")
					this.assistant().parts.push({ kind: frame.event, id: genId(), message: frame.message });
				break;
		}
	}
}
