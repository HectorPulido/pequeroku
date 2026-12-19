const root = document.documentElement;
const params = new URLSearchParams(location.search);
const themeToggle = document.getElementById("themeToggle");

function showTheme(theme) {
	root.dataset.theme = theme;
	themeToggle.title = theme === "dark" ? "Use light theme" : "Use dark theme";
	themeToggle.setAttribute("aria-label", themeToggle.title);
}

let theme = params.get("theme");
if (theme !== "light" && theme !== "dark") {
	try {
		theme = localStorage.getItem("theme");
	} catch {
		// Private browsing can block storage.
	}
}
showTheme(theme === "light" ? "light" : "dark");
themeToggle.addEventListener("click", () => {
	showTheme(root.dataset.theme === "dark" ? "light" : "dark");
	try {
		localStorage.setItem("theme", root.dataset.theme);
	} catch {
		// The choice still applies to this page.
	}
});
if (params.get("motion") === "off") root.classList.add("no-anim");
document.getElementById("year").textContent = new Date().getFullYear();

const menu = document.getElementById("navMenuToggle");
const nav = document.getElementById("primaryNav");
function toggleMenu(open) {
	menu.setAttribute("aria-expanded", String(open));
	document.body.classList.toggle("nav-open", open);
}
menu.addEventListener("click", () => toggleMenu(menu.ariaExpanded !== "true"));
document.addEventListener("click", (event) => {
	if (!menu.contains(event.target)) toggleMenu(false);
});
document.addEventListener("keydown", (event) => {
	if (event.key === "Escape" && menu.ariaExpanded === "true") {
		toggleMenu(false);
		menu.focus();
	}
});
document.addEventListener("focusin", (event) => {
	if (!nav.contains(event.target) && !menu.contains(event.target)) {
		toggleMenu(false);
	}
});
matchMedia("(min-width: 961px)").addEventListener("change", () =>
	toggleMenu(false),
);

for (const box of document.querySelectorAll(".console")) {
	const copy = box.querySelector(".copy-btn");
	const status = copy.querySelector("span");
	let reset;
	const tabs = [...box.querySelectorAll('[role="tab"]')];
	for (const [index, tab] of tabs.entries()) {
		tab.addEventListener("click", () => {
			status.textContent = "Copy";
			for (const item of tabs) {
				const selected = item === tab;
				item.setAttribute("aria-selected", String(selected));
				item.tabIndex = selected ? 0 : -1;
				document.getElementById(item.getAttribute("aria-controls")).hidden =
					!selected;
			}
		});
		tab.addEventListener("keydown", (event) => {
			const next = {
				ArrowLeft: (index + tabs.length - 1) % tabs.length,
				ArrowRight: (index + 1) % tabs.length,
				Home: 0,
				End: tabs.length - 1,
			}[event.key];
			if (next === undefined) return;
			event.preventDefault();
			tabs[next].focus();
			tabs[next].click();
		});
	}
	copy.addEventListener("click", async () => {
		const code = box.querySelector(
			":scope > pre code, [role=tabpanel]:not([hidden]) pre code",
		);
		try {
			await navigator.clipboard.writeText(code.textContent);
			status.textContent = "Copied!";
		} catch {
			window.getSelection().selectAllChildren(code);
			status.textContent = "Copy manually";
		}
		clearTimeout(reset);
		reset = setTimeout(() => {
			status.textContent = "Copy";
		}, 2500);
	});
}

document.querySelector('a[href="#demo"]')?.addEventListener("click", () => {
	const video = document.querySelector("#demo video");
	video.play().catch(() => {
		// Leave native controls available if autoplay is restricted.
	});
});

const stars = document.getElementById("ghStars");
if (stars) {
	fetch("https://api.github.com/repos/HectorPulido/pequeroku")
		.then((response) => (response.ok ? response.json() : null))
		.then((repo) => {
			if (!Number.isInteger(repo?.stargazers_count)) return;
			stars.querySelector("span").textContent = new Intl.NumberFormat("en", {
				notation: "compact",
			}).format(repo.stargazers_count);
			stars.hidden = false;
		})
		.catch(() => {
			// Keep the GitHub link usable offline and when rate-limited.
		});
}
