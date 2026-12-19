import { existsSync } from "node:fs";
import { chromium } from "playwright";

const BROWSER =
	process.env.E2E_BROWSER ||
	[
		"/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
		"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
		"/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
		"/Applications/Chromium.app/Contents/MacOS/Chromium",
	].find((p) => existsSync(p));

export function launchBrowser() {
	return chromium.launch({ executablePath: BROWSER, headless: true });
}
