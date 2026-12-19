import type { Tab } from "@/types/ide";

type Files = {
	call(action: string, payload: Record<string, unknown>): Promise<unknown>;
	revs?: Map<string, number>;
};
interface Document {
	tab: Tab;
	saved?: string;
	text?: string;
	revision?: number;
	loading?: Promise<void>;
	saving?: boolean;
}
export function getOrCreateTab(tabs: Tab[], path: string, now: number) {
	const existing = tabs.find((tab) => tab.path === path);
	if (existing) return { tabs, activeId: existing.id, reused: true };
	let id = String(now);
	while (tabs.some((tab) => tab.id === id)) id = String(++now);
	const tab = { id, path, title: path.split("/").pop() || path, isDirty: false };
	return { tabs: [...tabs, tab], activeId: id, reused: false };
}

// A completion belongs to the document object that started it. Even reopening
// the same path creates a new document, so old requests cannot replace its text.
export class EditorSession {
	private readonly files: Files;
	private docs = new Map<string, Document>();
	private active: Document | undefined;
	private listeners = new Set<() => void>();
	private snapshot = this.view();
	constructor(files: Files) {
		this.files = files;
	}
	private view() {
		return {
			activeTab: this.active?.tab.id ?? null,
			tabs: Array.from(this.docs.values(), (doc) => doc.tab),
			editorContent: this.active?.text ?? "",
			editable: this.active?.text !== undefined,
		};
	}
	subscribe = (listener: () => void) => {
		this.listeners.add(listener);
		return () => this.listeners.delete(listener);
	};
	getSnapshot = () => this.snapshot;
	private publish() {
		this.snapshot = this.view();
		for (const notify of this.listeners) notify();
	}
	private async load(doc: Document) {
		const path = doc.tab.path;
		try {
			const reply = (await this.files.call("read", { path })) as {
				found?: boolean;
				content?: string;
				rev?: number;
			};
			if (reply?.found === false || typeof reply?.content !== "string")
				throw new Error(`Unable to read ${path}.`);
			doc.text = doc.saved = reply.content;
			doc.revision = reply.rev;
			if (this.docs.get(doc.tab.id) === doc) this.publish();
		} catch (error) {
			if (this.docs.get(doc.tab.id) !== doc) return;
			this.close(doc.tab.id);
			throw error;
		}
	}
	openFile = async (path: string) => {
		const { activeId, tabs } = getOrCreateTab(this.snapshot.tabs, path, Date.now());
		let doc = this.docs.get(activeId);
		if (!doc) {
			doc = { tab: tabs[tabs.length - 1] };
			this.docs.set(activeId, doc);
		}
		this.active = doc;
		this.publish();
		doc.loading ??= this.load(doc);
		await doc.loading;
		return this.active === doc;
	};
	select = (id: string) => {
		const doc = this.docs.get(id);
		if (doc) {
			this.active = doc;
			this.publish();
		}
	};
	close = (id: string) => {
		const doc = this.docs.get(id);
		if (!doc) return;
		this.docs.delete(id);
		if (this.active === doc) this.active = Array.from(this.docs.values()).at(-1);
		this.publish();
	};
	private refreshDirty(doc: Document) {
		const isDirty = doc.text !== doc.saved;
		if (doc.tab.isDirty !== isDirty) {
			doc.tab = { ...doc.tab, isDirty };
			if (typeof window !== "undefined")
				window.dispatchEvent(
					new CustomEvent("editor-dirty-changed", {
						detail: { path: doc.tab.path, dirty: isDirty, source: "front-react:ide" },
					}),
				);
		}
		this.publish();
	}
	edit = (id: string | null, value: string) => {
		const doc = this.active;
		if (!doc || doc.tab.id !== id || doc.text === undefined || doc.text === value) return;
		doc.text = value;
		this.refreshDirty(doc);
	};
	saveActiveFile = async () => {
		const doc = this.active;
		if (!doc) return;
		if (doc.text === undefined) throw new Error("Wait for the file to finish loading.");
		if (doc.saving) throw new Error("This file is still being saved.");
		const path = doc.tab.path;
		const content = doc.text;
		if (doc.tab.isDirty) {
			doc.saving = true;
			try {
				await this.files.call("write", { path, content, prev_rev: doc.revision });
				if (this.docs.get(doc.tab.id) !== doc) throw new Error("The saved tab was closed.");
				doc.saved = content;
				doc.revision = this.files.revs?.get(path);
				this.refreshDirty(doc);
			} finally {
				doc.saving = false;
			}
		}
		if (this.active !== doc || doc.text !== content)
			throw new Error("The editor changed while saving. Check your latest edits before running.");
		return path;
	};
}
