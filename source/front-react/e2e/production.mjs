/** Smoke-test the Docker URL prefix and real clients without contacting a VM. */
import assert from "node:assert/strict";
import { launchBrowser } from "./browser.mjs";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { build, preview } from "vite";

const outDir = await mkdtemp(join(tmpdir(), "pr-ui-"));
const options = { base: "/app/", build: { outDir, emptyOutDir: true }, logLevel: "error" };
let server, browser;
try {
	await build(options);
	server = await preview({ ...options, preview: { host: "127.0.0.1", port: 0, open: false } });
	const base = server.resolvedUrls.local[0];
	browser = await launchBrowser();
	const page = await browser.newPage({ viewport: { width: 1360, height: 900 } });
	page.setDefaultTimeout(10000);
	const errors = [],
		commands = [],
		writes = [],
		assets = [];
	page.on("pageerror", (err) => errors.push(err.message));
	let name = "initial-vm";
	await page.route("**/*", (route) => {
		const url = new URL(route.request().url());
		if (url.origin !== new URL(base).origin) {
			errors.push("external " + url.host);
			return route.abort();
		}
		if (url.pathname === "/api/user/me/")
			return route.fulfill({
				json: {
					username: "qa",
					is_superuser: false,
					active_containers: 1,
					has_quota: true,
					quota: {},
				},
			});
		if (url.pathname === "/api/containers/")
			return route.fulfill({
				json: [
					{
						id: 7,
						name,
						username: "qa",
						status: "running",
						container_type_name: "test",
						created_at: "2026-01-01T00:00:00Z",
					},
				],
			});
		if (url.pathname.startsWith("/api/")) return route.fulfill({ json: [] });
		assets.push(url.pathname);
		return route.continue();
	});
	await page.routeWebSocket(/\/ws\/containers\//, (ws) => {
		ws.onMessage((msg) => {
			if (!String(msg).startsWith("__RESIZE__")) commands.push(String(msg));
		});
	});
	await page.routeWebSocket(/\/ws\/fs\//, (ws) => {
		ws.onMessage((raw) => {
			const { req_id, action, path, content, prev_rev } = JSON.parse(raw);
			const send = (frame) => ws.send(JSON.stringify({ event: "ok", req_id, ...frame }));
			if (action === "read_file")
				return send({
					data: {
						content: path === "/app/config.json" ? '{"run":"qa-run"}' : "original",
						found: true,
						rev: 3,
					},
				});
			if (action === "write_file") {
				writes.push({ path, content, prev_rev });
				return send(writes.length === 1 ? { event: "error", error: "test conflict" } : { rev: 4 });
			}
			send({ data: { entries: [] } });
		});
	});
	await page.addInitScript(() =>
		Object.defineProperty(window, "localStorage", {
			get() {
				throw new DOMException("Storage disabled", "SecurityError");
			},
		}),
	);
	await page.goto(base);
	await page
		.getByText(/initial-vm/)
		.first()
		.waitFor();
	name = "renamed-vm";
	await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
	await page
		.getByText(/renamed-vm/)
		.first()
		.waitFor();
	assert.equal(
		assets.some(
			(asset) =>
				asset.includes("xterm-") ||
				asset.includes("IDE-") ||
				asset.includes("AiStudio-") ||
				asset.includes("monaco/"),
		),
		false,
	);
	console.log("PASS dashboard refresh and on-demand routes");
	await page.goto(base + "ide?containerId=7");
	await page.locator(".monaco-editor .view-line").filter({ hasText: "original" }).first().click();
	await page.keyboard.press("End");
	await page.keyboard.type(" edit");
	await page.getByText("Unsaved", { exact: true }).waitFor();
	const run = page.getByRole("button", { name: "Run qa-run", exact: true });
	await run.click();
	await page.getByText("test conflict", { exact: true }).waitFor();
	assert.deepEqual(commands, []);
	assert.deepEqual(writes, [{ path: "/app/readme.txt", content: "original edit", prev_rev: 3 }]);
	await run.click();
	await page.getByText(/Sent "qa-run"/).waitFor();
	assert.deepEqual(commands, ["qa-run\r"]);
	assert.ok(assets.includes("/app/monaco/vs/loader.js"));
	assert.deepEqual(errors, []);
	await page.route("**/assets/AiStudio-*.js", (route) => route.abort());
	await page.getByRole("button", { name: "Open AI studio" }).click();
	await page.getByRole("button", { name: "Reload page" }).waitFor();
	console.log(
		"PASS production /app/ with local Monaco, save conflict and verified terminal dispatch",
	);
} finally {
	await browser?.close();
	await server?.close();
	await rm(outDir, { recursive: true, force: true });
}
