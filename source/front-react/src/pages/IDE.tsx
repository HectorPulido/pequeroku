import {
	CloudDownload,
	CloudUpload,
	FloppyDisk,
	FolderPlus,
	Globe,
	Menu,
	MultiplePagesPlus,
	Play,
	RefreshDouble,
	Search,
	Sparks,
} from "iconoir-react";
import type React from "react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import Header from "@/components/Header";
import Editor from "@/components/ide/Editor";
import FileTabs from "@/components/ide/FileTabs";
import FileTree from "@/components/ide/FileTree";
import GithubModal from "@/components/ide/GithubModal";
import ResizablePanel from "@/components/ide/ResizablePanel";
import { SearchPanel } from "@/components/ide/SearchPanel";
import TemplatesModal from "@/components/ide/TemplatesModal";
import TerminalPanel from "@/components/ide/TerminalPanel";
import UploadModal from "@/components/ide/UploadModal";
import BrowserDock from "@/components/preview/BrowserDock";
import { ACTION_DELAYS } from "@/constants";
import { useEditor } from "@/hooks/useEditor";
import { useFileTree } from "@/hooks/useFileTree";
import { useIsMobile } from "@/hooks/useIsMobile";
import { useLastFile } from "@/hooks/useLastFile";
import { useProjectRun } from "@/hooks/useProjectRun";
import { useTerminals } from "@/hooks/useTerminals";
import { alertStore } from "@/lib/alertStore";
import { buildCloneCommand } from "@/lib/cloneCommand";
import { detectLanguageFromPath } from "@/lib/langMap";
import { preferences } from "@/lib/preferences";
import { type Theme, themeManager } from "@/lib/theme";
import {
	applyTemplate,
	buildDownloadUrl,
	fetchTemplates,
	uploadFile,
} from "@/services/ide/actions";
import FileSystemWebService from "@/services/ide/FileSystemWebService";
import type { FileNode } from "@/types/ide";
import type { TemplateSummary } from "@/types/template";

const MissingContainer: React.FC<{ showHeader: boolean }> = ({ showHeader }) => (
	<div className="min-h-screen bg-[#0B1220] text-gray-200">
		{showHeader ? <Header /> : null}
		<div className="flex min-h-[60vh] items-center justify-center px-6">
			<div className="max-w-md rounded-xl border border-gray-800 bg-[#111827] p-6 text-sm shadow-lg shadow-indigo-900/10">
				<h1 className="mb-3 text-lg font-semibold text-white">Container unavailable</h1>
				<p className="text-gray-300">
					The IDE requires a valid <code>containerId</code> query parameter. Launch it from the
					dashboard or append <code>?containerId=&lt;id&gt;</code> to the URL and reload the page.
				</p>
			</div>
		</div>
	</div>
);

const findNodeByPath = (nodes: FileNode[], target: string): FileNode | null => {
	for (const node of nodes) {
		if (node.path === target) {
			return node;
		}
		if (node.children?.length) {
			const nested = findNodeByPath(node.children, target);
			if (nested) {
				return nested;
			}
		}
	}
	return null;
};

type LayoutProps = { containerId: string; showHeader: boolean };
const IDELayout = ({ containerId, showHeader }: LayoutProps) => {
	const [service, setService] = useState<InstanceType<typeof FileSystemWebService> | null>(null);
	useEffect(() => {
		let files: InstanceType<typeof FileSystemWebService> | undefined;
		let cancelled = false;
		queueMicrotask(() => {
			if (cancelled) return;
			files = new FileSystemWebService(containerId);
			setService(files);
		});
		return () => {
			cancelled = true;
			files?.close();
		};
	}, [containerId]);
	return service ? (
		<Workspace containerId={containerId} showHeader={showHeader} fileSystemService={service} />
	) : null;
};
const Workspace = ({
	containerId,
	showHeader,
	fileSystemService,
}: LayoutProps & { fileSystemService: InstanceType<typeof FileSystemWebService> }) => {
	const {
		fileTree,
		selectedFile,
		setSelectedFile,
		handleToggleFolder,
		handleAction: handleFileTreeAction,
		refreshTree,
		search,
		ensurePathVisible,
	} = useFileTree(containerId, fileSystemService);
	const {
		tabs,
		activeTab,
		editorContent,
		setEditorContent,
		openFile,
		handleCloseTab,
		handleTabChange,
		saveActiveFile,
		editable,
	} = useEditor(fileSystemService);
	const {
		terminalTabs,
		activeTerminalId,
		setActiveTerminalId,
		handleNewTerminal,
		handleCloseTerminal,
		sendToActiveTerminal,
		listSessions,
		clearTerminal,
	} = useTerminals(containerId);
	const isMobile = useIsMobile();
	const navigate = useNavigate();

	const openAiStudio = useCallback(() => {
		// Preserve the embedded mode: when the IDE is hosted inside the dashboard
		// modal (showHeader=false) keep the chrome hidden in the AI view too.
		if (
			tabs.some((tab) => tab.isDirty) &&
			!window.confirm("Discard unsaved edits and open AI studio?")
		)
			return;
		const suffix = showHeader ? "" : "&showHeader=1";
		navigate(`/ai?containerId=${containerId}${suffix}`);
	}, [containerId, navigate, showHeader, tabs]);

	const [sidebarState, setSidebarState] = useState<"open" | "collapsed">(() => {
		if (typeof window === "undefined") {
			return isMobile ? "collapsed" : "open";
		}
		const stored = preferences.getItem(`ide:${containerId}:sidebar`) as "open" | "collapsed" | null;
		if (stored === "open" || stored === "collapsed") {
			return stored;
		}
		return isMobile ? "collapsed" : "open";
	});
	const [consoleState, setConsoleState] = useState<"open" | "collapsed">(() => {
		if (typeof window === "undefined") return "open";
		return (preferences.getItem(`ide:${containerId}:console`) as "open" | "collapsed") ?? "open";
	});
	const [showSearch, setShowSearch] = useState(false);
	// Embedded browser panel (shared /browser page). `browserReloadKey` is bumped on
	// Run to force the iframe to reload and re-poll the freshly started app.
	const [browserOpen, setBrowserOpen] = useState(false);
	const [browserReloadKey, setBrowserReloadKey] = useState(0);
	const [isUploadModalOpen, setUploadModalOpen] = useState(false);
	const [isTemplatesModalOpen, setTemplatesModalOpen] = useState(false);
	const [isGithubModalOpen, setGithubModalOpen] = useState(false);
	const [theme, setTheme] = useState<Theme>(() => themeManager.get());
	const [cursor, setCursor] = useState<{ line: number; column: number }>({ line: 1, column: 1 });
	const [templates, setTemplates] = useState<TemplateSummary[]>([]);
	const [templatesLoading, setTemplatesLoading] = useState(false);
	const [templatesError, setTemplatesError] = useState<string | null>(null);
	const [reveal, setReveal] = useState<{ path: string; line: number } | null>(null);
	useLastFile(
		containerId,
		openFile,
		setSelectedFile,
		tabs.find((tab) => tab.id === activeTab)?.path,
		editable,
	);

	useEffect(() => {
		if (!isMobile) return;
		setSidebarState("collapsed");
		preferences.setItem(`ide:${containerId}:sidebar`, "collapsed");
	}, [containerId, isMobile]);

	useEffect(() => {
		const unsubscribe = themeManager.subscribe(setTheme);
		return unsubscribe;
	}, []);

	const selectedNode = useMemo(
		() => (selectedFile ? findNodeByPath(fileTree, selectedFile) : null),
		[fileTree, selectedFile],
	);
	const isSidebarCollapsed = sidebarState !== "open";
	const isTerminalCollapsed = consoleState !== "open";

	const onFileSelect = useCallback(
		(path: string) => {
			const node = findNodeByPath(fileTree, path);
			if (!node) {
				setSelectedFile(path);
				return;
			}
			setSelectedFile(path);
			if (node.type === "file") {
				void openFile(path).catch((error) =>
					alertStore.push({ message: error.message, variant: "error" }),
				);
			}
		},
		[fileTree, openFile, setSelectedFile],
	);

	const handleFileAction = useCallback(
		async (action: string, path: string, selectionType: string) => {
			if (action === "open") {
				onFileSelect(path);
				return;
			}
			if (action === "download") {
				const url = buildDownloadUrl(
					containerId,
					path,
					selectionType === "folder" ? "folder" : "file",
				);
				window.open(url, "_blank", "noopener,noreferrer");
				return;
			}
			try {
				const affected = tabs.filter((tab) => tab.path === path || tab.path.startsWith(`${path}/`));
				if ((action === "delete" || action === "rename") && affected.some((tab) => tab.isDirty))
					throw new Error("Save your edits before renaming or deleting this path.");
				const removed = await handleFileTreeAction(action, path, selectionType);
				if (removed) for (const tab of affected) handleCloseTab(tab.id);
			} catch (error) {
				const message = error instanceof Error ? error.message : "File action failed";
				alertStore.push({ message, variant: "error" });
			}
		},
		[containerId, handleFileTreeAction, handleCloseTab, onFileSelect, tabs],
	);

	const handleDownloadSelection = useCallback(() => {
		const fallback = fileTree[0] ?? null;
		const node = selectedNode ?? fallback;
		if (!node) {
			alertStore.push({
				message: "Select a file or folder before downloading.",
				variant: "info",
			});
			return;
		}
		const url = buildDownloadUrl(containerId, node.path, node.type);
		window.open(url, "_blank", "noopener,noreferrer");
	}, [containerId, fileTree, selectedNode]);

	const handleSearchResultClick = useCallback(
		async (path: string, line?: number) => {
			void ensurePathVisible(path);
			const normalizedPath = path.startsWith("/") ? path : `/app/${path}`.replace(/\/{2,}/g, "/");
			try {
				if (!(await openFile(normalizedPath))) return;
				setSelectedFile(normalizedPath);
			} catch (error) {
				const message = error instanceof Error ? error.message : "Failed to open file";
				alertStore.push({ message, variant: "error" });
				return;
			}
			if (typeof line === "number" && Number.isFinite(line)) {
				setReveal({ path: normalizedPath, line });
			}
		},
		[ensurePathVisible, openFile, setSelectedFile],
	);

	const openFileFromSlash = useCallback(
		async (rawPath: string) => {
			const trimmed = rawPath.trim();
			if (!trimmed) {
				alertStore.push({ message: "Provide a path to open.", variant: "warning" });
				return;
			}
			const normalized = trimmed.startsWith("/")
				? trimmed
				: `/app/${trimmed}`.replace(/\/{2,}/g, "/");
			try {
				if (!(await openFile(normalized))) return;
				setSelectedFile(normalized);
			} catch (error) {
				const message = error instanceof Error ? error.message : "Failed to open file";
				alertStore.push({ message, variant: "error" });
			}
		},
		[openFile, setSelectedFile],
	);

	const preview = useCallback(() => {
		setBrowserOpen(true);
		setBrowserReloadKey((key) => key + 1);
	}, []);
	const { runPort, runCommand, runLoading, handleRun, handleSaveActiveFile, hydrateRunConfig } =
		useProjectRun(containerId, fileSystemService, saveActiveFile, sendToActiveTerminal, preview);

	const loadTemplates = useCallback(async () => {
		setTemplatesLoading(true);
		setTemplatesError(null);
		try {
			const list = await fetchTemplates();
			setTemplates(list);
		} catch (error) {
			const message = error instanceof Error ? error.message : "Failed to load templates";
			setTemplatesError(message);
		} finally {
			setTemplatesLoading(false);
		}
	}, []);

	const refreshWorkspace = useCallback(async () => {
		await refreshTree();
		await hydrateRunConfig();
	}, [hydrateRunConfig, refreshTree]);

	const handleTemplateApply = useCallback(
		async (templateId: string, options: { destination: string; clean: boolean }) => {
			await applyTemplate(templateId, {
				containerId,
				destPath: options.destination,
				clean: options.clean,
			});
			await refreshWorkspace();
		},
		[containerId, refreshWorkspace],
	);

	useEffect(() => {
		if (!isTemplatesModalOpen) return;
		void loadTemplates();
	}, [isTemplatesModalOpen, loadTemplates]);

	const cloneRefresh = useRef<number | undefined>(undefined);
	useEffect(() => () => window.clearTimeout(cloneRefresh.current), []);
	const handleGithubClone = useCallback(
		async ({ url, basePath, clean }: { url: string; basePath: string; clean: boolean }) => {
			const command = buildCloneCommand(url, basePath, clean);
			if (!(await sendToActiveTerminal(command)))
				throw new Error("Connect a terminal before cloning a repository.");
			// Terminal commands have no completion acknowledgement. Refresh once as a convenience.
			window.clearTimeout(cloneRefresh.current);
			cloneRefresh.current = window.setTimeout(() => {
				void refreshWorkspace();
			}, ACTION_DELAYS.cloneRepoWaitMs);
		},
		[sendToActiveTerminal, refreshWorkspace],
	);

	const activeTabData = useMemo(() => tabs.find((tab) => tab.id === activeTab), [tabs, activeTab]);
	const editorLanguage = useMemo(
		() => detectLanguageFromPath(activeTabData?.path),
		[activeTabData?.path],
	);
	const defaultDestination = useMemo(() => {
		if (!selectedNode) return "/app";
		if (selectedNode.type === "folder") return selectedNode.path;
		const lastSlash = selectedNode.path.lastIndexOf("/");
		if (lastSlash <= 0) return "/app";
		return selectedNode.path.slice(0, lastSlash);
	}, [selectedNode]);

	const activeSelection = useMemo(() => {
		if (selectedNode) {
			return { path: selectedNode.path, type: selectedNode.type };
		}
		if (selectedFile) {
			return { path: selectedFile, type: "file" as const };
		}
		return { path: "/app", type: "folder" as const };
	}, [selectedFile, selectedNode]);

	const handleUpload = useCallback(
		async (file: File, destination?: string) => {
			const fallbackDestination = defaultDestination || "/app";
			const target = destination?.trim() || fallbackDestination;
			const result = await uploadFile(containerId, file, target);
			await refreshWorkspace();
			if (result && typeof (result as { dest?: string }).dest === "string") {
				const resolved = (result as { dest?: string }).dest ?? target;
				return resolved.trim() || target;
			}
			return target;
		},
		[containerId, defaultDestination, refreshWorkspace],
	);

	const handleDropFile = useCallback(
		async (destination: string, file: File) => {
			try {
				const effectiveDest = await handleUpload(file, destination);
				alertStore.push({
					message: `Uploaded ${file.name} → ${effectiveDest}`,
					variant: "success",
				});
			} catch (error) {
				const message = error instanceof Error ? error.message : "Upload failed";
				alertStore.push({ message, variant: "error" });
			}
		},
		[handleUpload],
	);

	useEffect(() => {
		const keyHandler = (event: KeyboardEvent) => {
			if (!(event.metaKey || event.ctrlKey)) {
				return;
			}
			const key = event.key.toLowerCase();
			if (key === "s") {
				event.preventDefault();
				void handleSaveActiveFile();
				return;
			}
			if (key === "enter") {
				event.preventDefault();
				void handleRun();
			}
		};
		window.addEventListener("keydown", keyHandler);
		return () => {
			window.removeEventListener("keydown", keyHandler);
		};
	}, [handleRun, handleSaveActiveFile]);

	const toggleSidebar = () => {
		const next = isSidebarCollapsed ? "open" : "collapsed";
		setSidebarState(next);
		preferences.setItem(`ide:${containerId}:sidebar`, next);
		if (next === "collapsed") setShowSearch(false);
		window.dispatchEvent(new CustomEvent("terminal-resize", { detail: { target: "sidebar" } }));
	};
	const toggleConsole = () => {
		const next = isTerminalCollapsed ? "open" : "collapsed";
		setConsoleState(next);
		preferences.setItem(`ide:${containerId}:console`, next);
		window.dispatchEvent(new CustomEvent("terminal-resize", { detail: { target: "console" } }));
	};

	return (
		<div className="h-screen flex flex-col bg-slate-50 text-slate-900 dark:bg-[#0B1220] dark:text-gray-200">
			{showHeader ? <Header /> : null}

			<div className="flex flex-1 overflow-hidden">
				<ResizablePanel
					side="left"
					storageKey={`ide:${containerId}:sidebar:px`}
					defaultWidth={240}
					maxWidth={720}
					isCollapsed={isSidebarCollapsed}
					onResize={() => {
						window.dispatchEvent(
							new CustomEvent("terminal-resize", { detail: { target: "sidebar" } }),
						);
					}}
				>
					<div className="h-full flex flex-col">
						<div className="border-b border-slate-200 px-3 py-2 flex items-center justify-between bg-slate-100 dark:border-gray-800 dark:bg-[#111827]">
							<div className="flex items-center gap-1 text-slate-500 dark:text-gray-400">
								<button
									onClick={() => {
										fileSystemService.reconnect();
										for (const tab of terminalTabs) tab.service?.reconnect();
										void refreshWorkspace();
									}}
									className="p-1 transition-colors hover:text-slate-900 dark:hover:text-white"
									title="Reload"
								>
									<RefreshDouble className="w-4 h-4" />
								</button>
								<button
									onClick={() =>
										handleFileAction("new-folder", activeSelection.path, activeSelection.type)
									}
									className="p-1 transition-colors hover:text-slate-900 dark:hover:text-white"
									title="Create folder"
								>
									<FolderPlus className="w-4 h-4" />
								</button>
								<button
									onClick={() =>
										handleFileAction("new-file", activeSelection.path, activeSelection.type)
									}
									className="p-1 transition-colors hover:text-slate-900 dark:hover:text-white"
									title="Create file"
								>
									<MultiplePagesPlus className="w-4 h-4" />
								</button>
								<button
									onClick={() => setUploadModalOpen(true)}
									className="p-1 transition-colors hover:text-slate-900 dark:hover:text-white"
									title="Upload"
								>
									<CloudUpload className="w-4 h-4" />
								</button>
								<button
									onClick={handleDownloadSelection}
									className="p-1 transition-colors hover:text-slate-900 dark:hover:text-white"
									title="Download"
								>
									<CloudDownload className="w-4 h-4" />
								</button>
								<button
									onClick={() => setShowSearch((prev) => !prev)}
									className={`p-1 transition-colors hover:text-slate-900 dark:hover:text-white ${showSearch ? "text-indigo-600 dark:text-white" : ""}`}
									title="Toggle search"
								>
									<Search className="w-4 h-4" />
								</button>
								<button
									onClick={toggleSidebar}
									className="p-1 transition-colors hover:text-slate-900 dark:hover:text-white"
									title="Toggle sidebar"
								>
									<Menu className="w-4 h-4" />
								</button>
							</div>
						</div>

						<SearchPanel
							showSearch={showSearch}
							search={search}
							handleSearchResultClick={handleSearchResultClick}
						/>
						<FileTree
							fileTree={fileTree}
							selectedFile={selectedFile}
							onSelect={onFileSelect}
							onToggle={handleToggleFolder}
							onAction={handleFileAction}
							onDropFile={handleDropFile}
						/>
					</div>
				</ResizablePanel>

				<div className="relative flex flex-1 flex-col overflow-hidden">
					{/* min-h-0 lets the editor area shrink cleanly when the console grows,
					    instead of pushing content out (flexbox min-height:auto default). */}
					<div className="flex min-h-0 flex-1 flex-col overflow-hidden">
						<FileTabs
							tabs={tabs}
							activeTab={activeTab}
							onTabChange={handleTabChange}
							onTabClose={handleCloseTab}
							rightActions={
								<div className="flex flex-wrap items-center gap-2">
									<button
										type="button"
										className={`inline-flex items-center gap-1 md:gap-2 rounded border px-3 py-1.5 text-xs transition hover:border-indigo-500 hover:text-white ${
											browserOpen ? "border-indigo-500 text-white" : "border-gray-700 text-gray-200"
										}`}
										onClick={() => setBrowserOpen((prev) => !prev)}
										aria-label="Toggle browser"
										title="Toggle embedded browser"
									>
										<Globe className="h-4 w-4" />
										<span className="hidden md:inline">Browser</span>
									</button>
									<button
										type="button"
										className="inline-flex items-center gap-1 md:gap-2 rounded border border-gray-700 px-3 py-1.5 text-xs text-gray-200 transition hover:border-indigo-500 hover:text-white"
										onClick={openAiStudio}
										aria-label="Open AI studio"
										title="Open AI studio"
									>
										<Sparks className="h-4 w-4" />
										<span className="hidden md:inline">AI</span>
									</button>
									<button
										type="button"
										className="inline-flex items-center gap-1 md:gap-2 rounded border border-gray-700 px-3 py-1.5 text-xs text-gray-200 transition hover:border-indigo-500 hover:text-white disabled:cursor-not-allowed disabled:opacity-60"
										onClick={() => void handleSaveActiveFile()}
										disabled={!editable}
										aria-label="Save file"
									>
										<FloppyDisk className="h-4 w-4" />
										<span className="hidden md:inline">Save</span>
									</button>
									<button
										type="button"
										className="inline-flex items-center gap-1 md:gap-2 rounded bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-indigo-500 disabled:cursor-not-allowed disabled:bg-indigo-600/60"
										onClick={() => void handleRun()}
										disabled={
											runLoading || (!runCommand && activeTabData?.path !== "/app/config.json")
										}
										title={
											runCommand
												? `Run "${runCommand}"`
												: "Define the run command in /app/config.json"
										}
										aria-label={runCommand ? `Run ${runCommand}` : "Run command"}
									>
										{runLoading ? (
											<span className="h-3.5 w-3.5 animate-spin rounded-full border border-white/70 border-t-transparent" />
										) : (
											<Play className="h-4 w-4" />
										)}
										<span className="hidden md:inline">{runLoading ? "Running..." : "Run"}</span>
									</button>
								</div>
							}
						/>
						<Editor
							key={editable ? activeTab : "loading"}
							readOnly={!editable}
							reveal={reveal && activeTabData?.path === reveal.path ? reveal : undefined}
							content={editorContent}
							onChange={setEditorContent}
							theme={theme}
							language={editorLanguage}
							isMobile={isMobile}
							onCursorChange={setCursor}
						/>
						{activeTabData ? (
							<div className="flex flex-none items-center justify-between gap-3 border-t border-slate-200 bg-slate-100 px-3 py-1 text-[11px] text-slate-500 dark:border-gray-800 dark:bg-[#111827] dark:text-gray-400">
								<div className="flex min-w-0 items-center gap-3">
									<span className="truncate font-mono">{activeTabData.path}</span>
									{activeTabData.isDirty ? (
										<span className="flex shrink-0 items-center gap-1 text-amber-500 dark:text-amber-400">
											<span className="h-1.5 w-1.5 rounded-full bg-amber-500 dark:bg-amber-400" />
											Unsaved
										</span>
									) : null}
								</div>
								<div className="flex shrink-0 items-center gap-3">
									<span>
										Ln {cursor.line}, Col {cursor.column}
									</span>
									<span className="uppercase">{editorLanguage || "plaintext"}</span>
								</div>
							</div>
						) : null}
					</div>
					<TerminalPanel
						terminalTabs={terminalTabs}
						activeTerminalId={activeTerminalId}
						onTabChange={setActiveTerminalId}
						onTabClose={handleCloseTerminal}
						onNewTab={handleNewTerminal}
						isCollapsed={isTerminalCollapsed}
						onToggleCollapse={toggleConsole}
						storageKey={`ide:${containerId}:console:px`}
						onToggleSidebar={toggleSidebar}
						onThemeClick={() => themeManager.toggle()}
						onTemplatesClick={() => setTemplatesModalOpen(true)}
						onGithubClick={() => setGithubModalOpen(true)}
						onAiClick={openAiStudio}
						onRunCommand={handleRun}
						onSaveActive={handleSaveActiveFile}
						onOpenFile={openFileFromSlash}
						onListSessions={listSessions}
						onClearActive={clearTerminal}
						onSendCommand={sendToActiveTerminal}
						theme={theme}
					/>
				</div>

				<BrowserDock
					containerId={containerId}
					open={browserOpen}
					onClose={() => setBrowserOpen(false)}
					port={runPort}
					reloadKey={browserReloadKey}
					storageKey={`ide:${containerId}:browser:px`}
				/>
			</div>

			<UploadModal
				isOpen={isUploadModalOpen}
				onClose={() => setUploadModalOpen(false)}
				onUpload={handleUpload}
				initialDestination={defaultDestination}
			/>
			<TemplatesModal
				isOpen={isTemplatesModalOpen}
				onClose={() => setTemplatesModalOpen(false)}
				templates={templates}
				loading={templatesLoading}
				error={templatesError}
				onReload={loadTemplates}
				onApply={handleTemplateApply}
				defaultDestination={defaultDestination}
			/>
			<GithubModal
				isOpen={isGithubModalOpen}
				onClose={() => setGithubModalOpen(false)}
				onClone={handleGithubClone}
			/>
		</div>
	);
};

const IDE: React.FC = () => {
	const [searchParams] = useSearchParams();
	const rawId = (searchParams.get("containerId") ?? "").trim();
	const shouldShowHeader = !searchParams.has("showHeader");

	if (!rawId) {
		return <MissingContainer showHeader={shouldShowHeader} />;
	}

	return <IDELayout key={rawId} containerId={rawId} showHeader={shouldShowHeader} />;
};

export default IDE;
