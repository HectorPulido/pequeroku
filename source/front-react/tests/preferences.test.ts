import assert from "node:assert/strict";
import { test } from "node:test";
import { preferences } from "@/lib/preferences";

test("optional preferences tolerate blocked browser storage", () => {
	const descriptor = Object.getOwnPropertyDescriptor(window, "localStorage");
	assert.ok(descriptor);
	try {
		Object.defineProperty(window, "localStorage", {
			configurable: true,
			get() {
				throw new Error("Storage is disabled");
			},
		});
		preferences.setItem("panel", "open");
		assert.equal(preferences.getItem("panel"), null);
		preferences.removeItem("panel");
	} finally {
		Object.defineProperty(window, "localStorage", descriptor);
	}
});
