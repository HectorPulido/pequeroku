import assert from "node:assert/strict";

export async function verifyChat(browser, base) {
	const page = await browser.newPage({ viewport: { width: 1200, height: 780 } });
	page.setDefaultTimeout(8000);
	const errors = [];
	const requests = [];
	const peers = [];
	page.on("pageerror", (e) => errors.push(e.message));
	await page.routeWebSocket(/\/ws\/ai\//, (ws) => {
		peers.push(ws);
		const send = (frame) => ws.send(JSON.stringify(frame));
		ws.onMessage((raw) => {
			const body = JSON.parse(raw);
			requests.push(body);
			if (body.action === "cancel") send({ event: "connected", ai_uses_left_today: 2 });
			else if (body.text === "/clear") send({ event: "error", message: "Save failed" });
			else if (body.action === "switch_conversation") {
				send({ event: "clear" });
				send({ event: "start_text", role: "user", index: 0 });
				send({ event: "text", content: "Another question" });
				send({ event: "finish_text" });
				send({ event: "conversations", conversations: [1, 2], current: 2 });
			} else if (body.text) {
				send({ event: "user_index", index: 1 });
				send({ event: "start_text" });
				send({ event: "text", content: "Working" });
				send({ event: "finish_text" });
				send({ event: "tool_call", name: "read" });
			}
		});
	});
	await page.goto(base + "/ai?containerId=1");
	const input = page.locator("textarea");
	await input.waitFor();
	const handshake = async () => {
		for (let i = 0; i < 80 && !peers.length; i++) await page.waitForTimeout(50);
		const ws = peers.at(-1);
		assert.ok(ws);
		ws.send(JSON.stringify({ event: "conversations", conversations: [1, 2], current: 1 }));
		ws.send(JSON.stringify({ event: "connected", ai_uses_left_today: 3 }));
		await page.getByText("Connected", { exact: true }).waitFor();
		return ws;
	};
	assert.equal(await input.isDisabled(), true);
	const ws = await handshake();
	assert.equal(peers.length, 1);
	await input.fill("x".repeat(3001));
	await input.press("Enter");
	await page.getByText(/3,000 characters/).waitFor();
	assert.equal(requests.length, 0);
	await input.fill("Question");
	await input.press("Enter");
	await page.getByText("Working", { exact: true }).waitFor();
	assert.equal(await page.getByText("New chat", { exact: true }).isDisabled(), true);
	await page.getByRole("button", { name: "Stop response" }).click();
	await page.getByText(/Turn stopped/).waitFor();
	assert.deepEqual(requests, [{ text: "Question" }, { action: "cancel" }]);
	await page.getByRole("button", { name: "Edit and retry" }).click();
	assert.equal(await input.inputValue(), "Question");
	assert.equal(requests.length, 2);
	await input.fill("/clear");
	await input.press("Enter");
	await page.getByText("Save failed").waitFor();
	await page.getByText("Chat 2", { exact: true }).click();
	await page.getByText("Another question", { exact: true }).last().waitFor();
	await page.getByText("You", { exact: true }).waitFor();
	assert.equal(await page.getByText("Working", { exact: true }).count(), 0);
	await ws.close({ code: 1000 });
	const count = peers.length;
	await page.getByText("Reconnect", { exact: true }).click();
	for (let i = 0; i < 80 && peers.length === count; i++) await page.waitForTimeout(50);
	await handshake();
	assert.equal(await page.getByText("You", { exact: true }).count(), 0);
	assert.deepEqual(errors, []);
	await page.close();
	console.log("PASS AI chat handshake, cancellation, failed clear, switch and reconnect");
}
