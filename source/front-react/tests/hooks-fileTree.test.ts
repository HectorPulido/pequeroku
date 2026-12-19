import { test } from "node:test";
import { strict as assert } from "node:assert";

import { buildFileTreeFromEntries, performFileAction, groupEntries } from "@/hooks/useFileTree";
import type { FileNode } from "@/types/ide";

test("buildFileTreeFromEntries nests folders and files correctly", () => {
	const tree = buildFileTreeFromEntries([
		{ name: "src", path: "/app/src", path_type: "folder" },
		{ name: "index.ts", path: "/app/src/index.ts", path_type: "file" },
		{ name: "README.md", path: "/app/README.md", path_type: "file" },
	]);

	assert.equal(tree.length, 1);
	const root = tree[0];
	assert.equal(root.name, "app");
	assert.equal(root.children?.length, 2);
	const srcFolder = root.children?.find((node: FileNode) => node.name === "src");
	assert.ok(srcFolder);
	assert.equal(srcFolder?.children?.[0].name, "index.ts");
});

test("performFileAction executes delete action when confirmed", async () => {
	const calls: Array<{ action: string; payload: Record<string, unknown> }> = [];
	const fs = {
		call: async (action: string, payload: Record<string, unknown>) => {
			calls.push({ action, payload });
			return { entries: [] };
		},
	};
	let refreshed = 0;

	await performFileAction(
		"delete",
		"/app/foo.txt",
		"file",
		fs,
		() => {
			refreshed += 1;
		},
		{
			confirm: () => true,
			prompt: () => null,
		},
	);

	assert.deepEqual(calls, [{ action: "delete_path", payload: { path: "/app/foo.txt" } }]);
	assert.equal(refreshed, 1);
});

test("performFileAction skips delete when cancelled", async () => {
	const fs = {
		call: async () => {
			throw new Error("should not call");
		},
	};

	await performFileAction("delete", "/app/foo.txt", "file", fs, () => {}, {
		confirm: () => false,
		prompt: () => null,
	});
});

test("performFileAction handles rename and new entries with proper destinations", async () => {
	const calls: Array<{ action: string; payload: Record<string, unknown> }> = [];
	const fs = {
		call: async (action: string, payload: Record<string, unknown>) => {
			calls.push({ action, payload });
			return { entries: [] };
		},
	};

	await performFileAction("rename", "/app/foo.txt", "file", fs, () => {}, {
		confirm: () => true,
		prompt: () => "bar.txt",
	});

	await performFileAction("new-file", "/app/src", "folder", fs, () => {}, {
		confirm: () => true,
		prompt: () => "new.ts",
	});

	await performFileAction("new-folder", "/app/src/index.ts", "file", fs, () => {}, {
		confirm: () => true,
		prompt: () => "components",
	});

	assert.deepEqual(calls, [
		{ action: "list_dirs", payload: { path: "/app" } },
		{ action: "move_path", payload: { src: "/app/foo.txt", dst: "/app/bar.txt" } },
		{ action: "list_dirs", payload: { path: "/app/src" } },
		{ action: "write", payload: { path: "/app/src/new.ts", content: "" } },
		{ action: "create_dir", payload: { path: "/app/src/components" } },
	]);
});

test("grouped directory listings exclude roots and duplicate paths", () => {
	const folder = { path: "/app/src", name: "src", path_type: "directory" as const };
	const result = groupEntries(
		["/app", "/app/src"],
		[
			{ ...folder, path: "/app" },
			folder,
			folder,
			{ path: "/app/src/a", name: "a", path_type: "file" },
		],
	);
	assert.deepEqual(result.get("/app"), [{ ...folder, path_type: "folder" }]);
	assert.equal(result.get("/app/src")?.length, 1);
});
test("new-file refuses to truncate an existing file", async () => {
	const calls: string[] = [];
	await assert.rejects(
		performFileAction(
			"new-file",
			"/app",
			"folder",
			{
				call: async (action) => {
					calls.push(action);
					return { entries: [{ path: "/app/x" }] };
				},
			},
			() => {},
			{ confirm: () => true, prompt: () => "x" },
		),
		/already exists/,
	);
	assert.deepEqual(calls, ["list_dirs"]);
});
