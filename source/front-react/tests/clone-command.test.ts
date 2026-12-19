import assert from "node:assert/strict";
import { test } from "node:test";
import { buildCloneCommand } from "@/lib/cloneCommand";

test("clone checks for a populated subdirectory before cleaning the destination", () => {
	const command = buildCloneCommand("https://example.invalid/project", "/samples/demo", true);
	assert.match(command, /cd -P/);
	assert.ok(command.indexOf("files[@]") < command.indexOf("find /app"));
	assert.ok(command.endsWith("'samples/demo'"));
	assert.throws(() => buildCloneCommand("repo", "../outside", true));
});
test("ordinary clone never cleans the workspace", () => {
	const command = buildCloneCommand("https://example.invalid/project", "example's dir", false);
	assert.ok(!command.includes("find /app"));
	assert.ok(command.endsWith("'example'\\''s dir'"));
});
