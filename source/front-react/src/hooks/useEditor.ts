import { useCallback, useEffect, useMemo, useSyncExternalStore } from "react";
import { EditorSession } from "@/lib/editorSession";

export { getOrCreateTab } from "@/lib/editorSession";

type Files = InstanceType<typeof import("@/services/ide/FileSystemWebService").default>;

export function useEditor(service: Files) {
	const session = useMemo(() => new EditorSession(service), [service]);
	const state = useSyncExternalStore(session.subscribe, session.getSnapshot);
	const handleCloseTab = useCallback(
		(id: string) => {
			const tab = session.getSnapshot().tabs.find((tab) => tab.id === id);
			if (tab?.isDirty && !window.confirm(`Discard unsaved changes to ${tab.path}?`)) return;
			session.close(id);
		},
		[session],
	);
	const dirty = state.tabs.some((tab) => tab.isDirty);
	useEffect(() => {
		if (!dirty) return;
		const warn = (event: BeforeUnloadEvent) => {
			event.preventDefault();
			event.returnValue = true;
		};
		window.addEventListener("beforeunload", warn);
		return () => window.removeEventListener("beforeunload", warn);
	}, [dirty]);
	return {
		...state,
		handleCloseTab,
		handleTabChange: session.select,
		openFile: session.openFile,
		saveActiveFile: session.saveActiveFile,
		setEditorContent: useCallback(
			(text: string) => session.edit(state.activeTab, text),
			[session, state.activeTab],
		),
	};
}
