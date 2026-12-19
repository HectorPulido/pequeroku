import { useCallback, useEffect, useRef, useState } from "react";
import { alertStore } from "@/lib/alertStore";
import { fetchRunConfig } from "@/services/ide/actions";

type Files = InstanceType<typeof import("@/services/ide/FileSystemWebService").default>;
const failure = (error: unknown) =>
	alertStore.push({
		message: error instanceof Error ? error.message : "Project command failed.",
		variant: "error",
	});

export function useProjectRun(
	containerId: string,
	service: Files,
	save: () => Promise<string | undefined>,
	send: (command: string) => Promise<boolean>,
	preview: () => void,
) {
	const [config, setConfig] = useState<Awaited<ReturnType<typeof fetchRunConfig>>>({
		run: null,
		port: null,
	});
	const [running, setRunning] = useState(false);
	const busy = useRef(false);
	const version = useRef(0);
	const mounted = useRef(false);
	const hydrateRunConfig = useCallback(async () => {
		const id = ++version.current;
		const next = await fetchRunConfig(containerId, service);
		if (id === version.current && mounted.current) setConfig(next);
		return next;
	}, [containerId, service]);
	useEffect(() => {
		mounted.current = true;
		let cancelled = false;
		queueMicrotask(() => {
			if (!cancelled) void hydrateRunConfig();
		});
		return () => {
			cancelled = true;
			mounted.current = false;
		};
	}, [hydrateRunConfig]);

	const handleSaveActiveFile = useCallback(async () => {
		try {
			const path = await save();
			if (!path || !mounted.current) return;
			if (path === "/app/config.json") await hydrateRunConfig();
			alertStore.push({ message: `File ${path} saved.`, variant: "success" });
		} catch (error) {
			failure(error);
		}
	}, [save, hydrateRunConfig]);

	const handleRun = useCallback(async () => {
		if (busy.current) return;
		busy.current = true;
		setRunning(true);
		try {
			await save();
			if (!mounted.current) return;
			const { run } = await hydrateRunConfig();
			if (!mounted.current) return;
			if (!run) throw new Error("No run command configured. Check /app/config.json.");
			if (!(await send(run))) throw new Error("Connect a terminal before running the project.");
			if (!mounted.current) return;
			alertStore.push({ message: `Sent "${run}" to the terminal.`, variant: "success" });
			preview();
		} catch (error) {
			if (mounted.current) failure(error);
		} finally {
			busy.current = false;
			setRunning(false);
		}
	}, [save, hydrateRunConfig, preview, send]);
	return {
		runPort: config.port,
		runCommand: config.run,
		runLoading: running,
		handleRun,
		handleSaveActiveFile,
		hydrateRunConfig,
	};
}
