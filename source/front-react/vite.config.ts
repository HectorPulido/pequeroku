import { cpSync, readFileSync } from "node:fs";
import path from "path";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

const rawBase = process.env.FRONT_REACT_BASE ?? "/";
const ensureLeadingSlash = rawBase.startsWith("/") ? rawBase : `/${rawBase}`;
const base =
	ensureLeadingSlash === "/"
		? "/"
		: ensureLeadingSlash.endsWith("/")
			? ensureLeadingSlash
			: `${ensureLeadingSlash}/`;

const monaco = path.resolve(__dirname, "node_modules/monaco-editor");
export default defineConfig({
	base,
	// Cache the terminal engine independently from IDE releases.
	build: {
		rollupOptions: {
			output: {
				manualChunks(id) {
					if (id.includes("/node_modules/@xterm/xterm/")) return "xterm";
				},
			},
		},
	},
	plugins: [
		react(),
		tailwindcss(),
		{
			name: "monaco-assets",
			// The AMD bootstrap is a static asset. Vite's JS transform would
			// otherwise try to load a source map omitted by the Monaco package.
			configureServer(server) {
				const loader = readFileSync(path.join(monaco, "min/vs/loader.js"));
				const url = server.config.base + "node_modules/monaco-editor/min/vs/loader.js";
				server.middlewares.use((req, res, next) => {
					if (req.url !== url) return next();
					res.setHeader("Content-Type", "application/javascript");
					res.end(loader);
				});
			},
			writeBundle({ dir }) {
				if (!dir) throw new Error("Missing output directory");

				cpSync(path.join(monaco, "min/vs"), path.join(dir, "monaco/vs"), { recursive: true });
				for (const file of ["LICENSE", "ThirdPartyNotices.txt"])
					cpSync(path.join(monaco, file), path.join(dir, "monaco", file));
			},
		},
	],
	resolve: {
		alias: {
			"@": path.resolve(__dirname, "./src"),
		},
	},
});
