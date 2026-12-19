// Storage may be denied in embedded browsers or full in private sessions.
export const preferences = {
	getItem(key: string): string | null {
		try {
			return window.localStorage.getItem(key);
		} catch {
			return null;
		}
	},
	setItem(key: string, value: string) {
		try {
			window.localStorage.setItem(key, value);
		} catch {
			/* Keep in-memory settings. */
		}
	},
	removeItem(key: string) {
		try {
			window.localStorage.removeItem(key);
		} catch {
			/* A missing preference is harmless. */
		}
	},
};
