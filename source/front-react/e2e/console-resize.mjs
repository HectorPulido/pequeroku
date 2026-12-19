import { verifyChat } from "./chat.mjs";
/**
 * End-to-end layout guard for the IDE console/editor split, run against the
 * in-memory mocks (no backend needed). Reproduces the "growing the console hides
 * Monaco" bug: it drags the console resize handle far up on a short viewport and
 * asserts the editor (Monaco) stays visible.
 *
 * Usage:  pnpm test:e2e         (spawns `vite --mode mock`, runs, tears down)
 * Browser: set E2E_BROWSER to a Chromium-based executable, else auto-detected.
 */
import { createServer } from "vite";
import { launchBrowser } from "./browser.mjs";
const measure = () => {
	const handle = document.querySelector('button[aria-label="Resize console"]');
	const panel = handle?.parentElement ?? null;
	const column = panel?.parentElement ?? null;
	const editorArea = document.querySelector("div.min-h-0");
	const monaco = document.querySelector(".monaco-editor");
	const h = (el) => (el ? Math.round(el.getBoundingClientRect().height) : null);
	return { col: h(column), editor: h(editorArea), monaco: h(monaco), panel: h(panel) };
};

const dragUp = async (page, px) => {
	const box = await page.locator('button[aria-label="Resize console"]').boundingBox();
	const x = box.x + box.width / 2;
	const y = box.y + box.height / 2;
	await page.mouse.move(x, y);
	await page.mouse.down();
	await page.mouse.move(x, y - px, { steps: 24 });
	await page.mouse.up();
	await page.waitForTimeout(300);
};

const main = async () => {
	const vite = await createServer({
		mode: "mock",
		server: { host: "127.0.0.1", port: 0, open: false },
	});
	let browser;
	try {
		await vite.listen();
		const BASE = vite.resolvedUrls.local[0].replace(/\/$/, "");
		browser = await launchBrowser();
		await verifyChat(browser, BASE);
		const page = await browser.newPage({ viewport: { width: 1400, height: 480 } });
		const errors = [];
		page.on("pageerror", (err) => errors.push(err.message));
		await page.goto(`${BASE}/ide?containerId=1`, { waitUntil: "domcontentloaded" });
		await page.waitForSelector('button[aria-label="Resize console"]', { timeout: 15000 });
		await page.waitForSelector(".monaco-editor", { timeout: 15000 });

		// Grow the console far past the viewport; the CSS/JS cap must keep the editor.
		await dragUp(page, 600);
		const m = await page.evaluate(measure);

		const failures = [...errors];
		if (!m.monaco || m.monaco < 100) failures.push(`Monaco too short: ${m.monaco}px (want >=100)`);
		if (!m.editor || m.editor < 180) failures.push(`Editor area too short: ${m.editor}px (>=180)`);
		if (m.panel && m.col && m.panel > m.col - 180) {
			failures.push(`Console covers editor: panel ${m.panel}px of col ${m.col}px`);
		}

		if (failures.length) {
			console.error("FAIL console-resize:", JSON.stringify(m));
			for (const f of failures) console.error("  -", f);
			process.exitCode = 1;
		} else {
			console.log(
				"PASS console-resize: editor stays visible when console grows:",
				JSON.stringify(m),
			);
		}
	} finally {
		await browser?.close();
		await vite.close();
	}
};

main().catch((e) => {
	console.error("ERROR", e);
	process.exit(1);
});
