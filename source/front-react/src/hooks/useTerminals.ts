import { useCallback, useEffect, useRef, useState } from "react";
import TerminalWebService from "@/services/ide/TerminalWebService";
import type { TerminalTab } from "@/types/ide";

export function generateTerminalId(currentCount: number): string {
	return `s${currentCount + 1}`;
}

// The session id (`s1`, `s2`, …) is the backend key; the tab label is the
// human-friendly form. Anything that isn't an `sN` id falls back to itself.
export function terminalTitleFromId(id: string): string {
	const match = /^s(\d+)$/.exec(id);
	return match ? `Terminal ${match[1]}` : id;
}

const buildNextId = (existing: TerminalTab[], desired?: string) => {
	if (desired && !existing.some((tab) => tab.id === desired)) {
		return desired;
	}
	let index = existing.length;
	let candidate = generateTerminalId(index);
	while (existing.some((tab) => tab.id === candidate)) {
		index += 1;
		candidate = generateTerminalId(index);
	}
	return candidate;
};

export const useTerminals = (containerId: string) => {
	const [terminalTabs, setTerminalTabs] = useState<TerminalTab[]>([]);
	const [activeTerminalId, setActiveTerminalId] = useState<string | null>(null);
	const tabsRef = useRef<TerminalTab[]>([]);
	const activeIdRef = useRef<string | null>(null);
	const lastCreatedIdRef = useRef<string | null>(null);

	const disposeTabs = useCallback((tabs: TerminalTab[]) => {
		tabs.forEach((tab) => {
			try {
				tab.resizeObserver?.disconnect();
			} catch (error) {
				console.error("terminal resize observer disconnect failed", error);
			}
			tab.resizeObserver = null;
			try {
				tab.fitAddon?.dispose();
			} catch (error) {
				console.error("terminal fit addon dispose failed", error);
			}
			tab.fitAddon = null;
			try {
				tab.terminal?.dispose();
			} catch (error) {
				console.error("terminal dispose failed", error);
			}
			try {
				tab.service?.close();
			} catch (error) {
				console.error("terminal service close failed", error);
			}
		});
	}, []);

	const createTab = useCallback(
		(id: string): TerminalTab => ({
			id,
			title: terminalTitleFromId(id),
			terminal: null,
			fitAddon: null,
			service: new TerminalWebService(containerId, id),
		}),
		[containerId],
	);

	const setTabs = useCallback((updater: (prev: TerminalTab[]) => TerminalTab[]) => {
		const next = updater(tabsRef.current);
		tabsRef.current = next;
		setTerminalTabs(next);
	}, []);

	const focusTab = useCallback((id: string | null) => {
		activeIdRef.current = id;
		setActiveTerminalId(id);
	}, []);

	const handleNewTerminal = useCallback(
		(desiredId?: string) => {
			setTabs((prev) => {
				const id = buildNextId(prev, desiredId);
				lastCreatedIdRef.current = id;
				const nextTabs = [...prev, createTab(id)];
				focusTab(id);
				return nextTabs;
			});
		},
		[createTab, focusTab, setTabs],
	);

	const handleCloseTerminal = useCallback(
		(id: string) => {
			setTabs((prev) => {
				const tab = prev.find((entry) => entry.id === id);
				if (tab) disposeTabs([tab]);
				const nextTabs = prev.filter((entry) => entry.id !== id);
				if (activeIdRef.current === id) {
					focusTab(nextTabs[nextTabs.length - 1]?.id ?? nextTabs[0]?.id ?? null);
				}
				return nextTabs;
			});
		},
		[disposeTabs, focusTab, setTabs],
	);

	useEffect(() => {
		let cancelled = false;
		queueMicrotask(() => {
			if (!cancelled && !tabsRef.current.length) handleNewTerminal();
		});
		return () => {
			cancelled = true;
			disposeTabs(tabsRef.current);
			tabsRef.current = [];
			lastCreatedIdRef.current = null;
			activeIdRef.current = null;
		};
	}, [disposeTabs, handleNewTerminal]);

	const sendToActive = useCallback(
		async (input: string) => {
			const payload = input.endsWith("\r") ? input : `${input}\r`;
			if (!tabsRef.current.length) {
				handleNewTerminal();
			}

			let activeId = activeIdRef.current;
			if (!activeId) {
				activeId = tabsRef.current[0]?.id ?? lastCreatedIdRef.current ?? null;
				if (!activeId) return false;
				focusTab(activeId);
			}

			const tab = tabsRef.current.find((entry) => entry.id === activeId);
			if (!tab?.service) return false;

			try {
				await tab.service.waitOpen();
				if (
					activeIdRef.current !== tab.id ||
					!tabsRef.current.includes(tab) ||
					!tab.service.send(payload)
				)
					return false;
				tab.terminal?.focus();
				return true;
			} catch (error) {
				console.error("terminal send failed", error);
				return false;
			}
		},
		[focusTab, handleNewTerminal],
	);

	const clearTerminal = useCallback((id: string | null) => {
		if (!id) return;
		const tab = tabsRef.current.find((entry) => entry.id === id);
		tab?.terminal?.clear();
	}, []);

	const resetTerminals = useCallback(() => {
		disposeTabs(tabsRef.current);
		tabsRef.current = [];
		setTerminalTabs([]);
		focusTab(null);
		lastCreatedIdRef.current = null;
		handleNewTerminal("s1");
	}, [disposeTabs, focusTab, handleNewTerminal]);

	return {
		terminalTabs,
		activeTerminalId,
		setActiveTerminalId: focusTab,
		handleNewTerminal,
		handleCloseTerminal,
		listSessions: () => tabsRef.current.map((tab) => tab.id),
		sendToActiveTerminal: sendToActive,
		clearTerminal,
		resetTerminals,
	};
};
