import { useEffect, useRef } from "react";
import { preferences } from "@/lib/preferences";

export function useLastFile(
	containerId: string,
	open: (path: string) => Promise<boolean>,
	select: (path: string) => void,
	path: string | undefined,
	loaded: boolean,
) {
	const key = `ide:${containerId}:last-file`;
	const hadFile = useRef(false);
	useEffect(() => {
		let cancelled = false;
		async function restore() {
			let stored = preferences.getItem(key)?.trim() ?? "";
			if (stored && !stored.startsWith("/")) stored = `/${stored}`;
			for (const candidate of new Set([stored, "/app/readme.txt"])) {
				if (cancelled || !candidate) continue;
				try {
					const active = await open(candidate);
					if (!cancelled && active) select(candidate);
					return;
				} catch {
					if (hadFile.current) return;
				}
			}
		}
		queueMicrotask(() => void restore());
		return () => {
			cancelled = true;
		};
	}, [key, open, select]);

	useEffect(() => {
		if (path && loaded) {
			hadFile.current = true;
			preferences.setItem(key, path);
		} else if (!path && hadFile.current) preferences.removeItem(key);
	}, [key, path, loaded]);
}
