import { useCallback, useEffect, useRef, useState } from "react";
import { alertStore } from "@/lib/alertStore";
import { signatureFrom } from "@/lib/signature";
import { listContainers } from "@/services/containers";
import { fetchCurrentUser } from "@/services/user";
import type { Container } from "@/types/container";
import type { UserInfo } from "@/types/user";

const WARNING_STORAGE_KEY = "pequeroku:dashboard:tos-warning-shown";

const PLATFORM_WARNING = [
	"📜 Important Notice (Pequeroku)",
	"1. Pequeroku provides no warranty or official support. Help is community-based and not guaranteed.",
	"2. Illegal activity or behaviour that compromises the platform is forbidden.",
	"3. Nothing on Pequeroku is private; VMs are monitored for security.",
	"4. Administrators may revoke access at any time.",
	"5. Users are responsible for any misuse of the platform.",
	"6. Excessive resource usage (mining, spam, attacks) is prohibited and may be terminated without notice.",
	"7. Using Pequeroku implies acceptance of these terms.",
].join("\n");

export function useDashboardData() {
	const [user, setUser] = useState<UserInfo | null>(null);
	const [containers, setContainers] = useState<Container[]>([]);
	const [hasLoadedContainers, setHasLoadedContainers] = useState(false);

	const abortRef = useRef<AbortController | null>(null);
	const mountedRef = useRef(true);
	const userVersion = useRef(0);
	const signatureRef = useRef<string>("");

	useEffect(() => {
		mountedRef.current = true;
		return () => {
			mountedRef.current = false;

			if (abortRef.current) abortRef.current.abort();
		};
	}, []);

	const refreshUser = useCallback(async () => {
		const attempt = ++userVersion.current;
		try {
			const info = await fetchCurrentUser();
			if (!mountedRef.current || attempt !== userVersion.current) return;
			setUser(info);
			if (!info.is_superuser) {
				try {
					if (window.sessionStorage.getItem(WARNING_STORAGE_KEY)) return;
					window.sessionStorage.setItem(WARNING_STORAGE_KEY, "1");
				} catch {
					/* Session storage is optional. */
				}

				alertStore.push({
					message: PLATFORM_WARNING,
					variant: "warning",
					dismissible: true,
				});
			}
		} catch (error) {
			const message = error instanceof Error ? error.message : "Unable to fetch user data";
			alertStore.push({ message, variant: "error" });
		}
	}, []);

	const refreshContainers = useCallback(async ({ lazy }: { lazy: boolean }) => {
		if (lazy && (abortRef.current || document.hidden)) return;
		if (abortRef.current) {
			abortRef.current.abort();
		}
		const controller = new AbortController();
		abortRef.current = controller;

		try {
			const data = await listContainers({
				signal: controller.signal,
				suppressLoader: lazy,
			});
			if (!mountedRef.current || controller.signal.aborted) return;
			const sorted = [...data].sort((a, b) => a.id - b.id);
			const sig = signatureFrom(sorted);
			if (lazy && sig === signatureRef.current) return;
			signatureRef.current = sig;
			setContainers(sorted);
			setHasLoadedContainers(true);
		} catch (error) {
			if (lazy || controller.signal.aborted) return;
			const message = error instanceof Error ? error.message : "Unable to fetch containers";
			alertStore.push({ message, variant: "error" });
		} finally {
			if (abortRef.current === controller) abortRef.current = null;
		}
	}, []);
	useEffect(() => {
		let cancelled = false;
		queueMicrotask(() => {
			if (cancelled) return;
			void refreshUser();
			void refreshContainers({ lazy: false });
		});
		const poll = () => void refreshContainers({ lazy: true });
		const timer = setInterval(poll, 5000);
		document.addEventListener("visibilitychange", poll);
		return () => {
			cancelled = true;
			clearInterval(timer);
			document.removeEventListener("visibilitychange", poll);
		};
	}, [refreshUser, refreshContainers]);

	return { user, containers, hasLoadedContainers, refreshUser, refreshContainers };
}
