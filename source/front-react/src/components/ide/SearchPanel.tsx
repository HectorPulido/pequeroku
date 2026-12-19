import { memo, useCallback, useRef, useState } from "react";
import { alertStore } from "@/lib/alertStore";
import type {
	FileSystemSearchOptions,
	FileSystemSearchResult,
} from "@/services/ide/FileSystemWebService";

interface Props {
	showSearch: boolean;
	search: (input: FileSystemSearchOptions) => Promise<FileSystemSearchResult[]>;
	handleSearchResultClick: (path: string, line?: number) => Promise<void>;
}
export const SearchPanel = memo(function SearchPanel({
	showSearch,
	search,
	handleSearchResultClick,
}: Props) {
	const sequence = useRef(0);
	const [searchPattern, setSearchPattern] = useState("");
	const [searchInclude, setSearchInclude] = useState("");
	const [searchExclude, setSearchExclude] = useState(".git,.venv");
	const [searchCaseSensitive, setSearchCaseSensitive] = useState(false);
	const [searchResults, setSearchResults] = useState<FileSystemSearchResult[]>([]);
	const [searchLoading, setSearchLoading] = useState(false);
	const [searchPerformed, setSearchPerformed] = useState(false);
	const handleSearch = useCallback(async () => {
		const pattern = searchPattern.trim();
		if (!pattern) {
			alertStore.push({ message: "Enter a search pattern before searching.", variant: "warning" });
			return;
		}
		const request = ++sequence.current;
		setSearchLoading(true);
		try {
			const results = await search({
				pattern,
				includeGlobs: searchInclude.trim() || undefined,
				excludeDirs: searchExclude.trim() || undefined,
				caseSensitive: searchCaseSensitive,
			});
			if (request !== sequence.current) return;
			setSearchResults(results);
			setSearchPerformed(true);
		} catch (error) {
			if (request !== sequence.current) return;
			const message = error instanceof Error ? error.message : "Search failed";
			alertStore.push({ message, variant: "error" });
		} finally {
			if (request === sequence.current) setSearchLoading(false);
		}
	}, [searchPattern, searchInclude, searchExclude, searchCaseSensitive, search]);

	const handleSearchKey = useCallback(
		(event: React.KeyboardEvent<HTMLInputElement>) => {
			if (event.key === "Enter") {
				event.preventDefault();
				void handleSearch();
			}
		},
		[handleSearch],
	);

	const handleClearSearch = () => {
		sequence.current++;
		setSearchLoading(false);
		setSearchPattern("");
		setSearchInclude("");
		setSearchExclude(".git,.venv");
		setSearchCaseSensitive(false);
		setSearchResults([]);
		setSearchPerformed(false);
	};

	return (
		showSearch && (
			<div className="border-b border-slate-200 bg-slate-100 px-3 py-3 space-y-3 dark:border-gray-800 dark:bg-[#0B1220]">
				<div className="space-y-2">
					<input
						type="text"
						value={searchPattern}
						onChange={(event) => setSearchPattern(event.target.value)}
						onKeyDown={handleSearchKey}
						placeholder="Search pattern..."
						className="w-full rounded border border-slate-300 bg-white px-3 py-2 text-sm text-slate-800 placeholder:text-slate-400 focus:outline-none focus:ring-1 focus:ring-indigo-500 dark:border-gray-800 dark:bg-[#111827] dark:text-gray-200"
					/>
					<div className="flex flex-col gap-2 sm:flex-row">
						<input
							type="text"
							value={searchInclude}
							onChange={(event) => setSearchInclude(event.target.value)}
							placeholder="Include globs (comma separated)"
							className="flex-1 rounded border border-slate-300 bg-white px-3 py-2 text-sm text-slate-800 placeholder:text-slate-400 focus:outline-none focus:ring-1 focus:ring-indigo-500 dark:border-gray-800 dark:bg-[#111827] dark:text-gray-200"
						/>
						<input
							type="text"
							value={searchExclude}
							onChange={(event) => setSearchExclude(event.target.value)}
							placeholder="Exclude directories"
							className="flex-1 rounded border border-slate-300 bg-white px-3 py-2 text-sm text-slate-800 placeholder:text-slate-400 focus:outline-none focus:ring-1 focus:ring-indigo-500 dark:border-gray-800 dark:bg-[#111827] dark:text-gray-200"
						/>
					</div>
				</div>

				<div className="flex flex-wrap items-center justify-between gap-3 text-xs text-slate-600 dark:text-gray-400">
					<label className="inline-flex items-center gap-2">
						<input
							type="checkbox"
							className="h-3.5 w-3.5 rounded border border-slate-400 bg-transparent accent-indigo-500 dark:border-gray-600"
							checked={searchCaseSensitive}
							onChange={(event) => setSearchCaseSensitive(event.target.checked)}
						/>
						Case sensitive
					</label>
					<div className="flex items-center gap-2">
						<button
							type="button"
							onClick={handleClearSearch}
							className="rounded border border-slate-300 px-3 py-1.5 text-xs uppercase tracking-wide text-slate-600 transition hover:border-slate-400 hover:text-slate-900 dark:border-gray-700 dark:text-gray-300 dark:hover:border-gray-500 dark:hover:text-white"
						>
							Clear
						</button>
						<button
							type="button"
							onClick={() => void handleSearch()}
							disabled={searchLoading}
							className="inline-flex items-center gap-2 rounded border border-indigo-500 bg-indigo-500 px-3 py-1.5 text-xs font-semibold uppercase tracking-wide text-white transition hover:bg-indigo-600 disabled:cursor-not-allowed disabled:opacity-60"
						>
							{searchLoading ? (
								<span className="h-3.5 w-3.5 animate-spin rounded-full border border-white/60 border-t-transparent" />
							) : (
								"Search"
							)}
						</button>
					</div>
				</div>

				<div className="max-h-64 overflow-y-auto rounded border border-slate-200 bg-white dark:border-gray-800 dark:bg-[#0B1220]">
					{searchLoading ? (
						<div className="flex items-center justify-center gap-2 px-4 py-6 text-xs text-slate-500 dark:text-gray-400">
							<span className="h-4 w-4 animate-spin rounded-full border border-indigo-400 border-t-transparent" />
							Searching...
						</div>
					) : searchResults.length > 0 ? (
						<ul className="divide-y divide-slate-200 text-sm text-slate-700 dark:divide-gray-800 dark:text-gray-200">
							{searchResults.map((result) => {
								const relativePath = result.path.startsWith("/app/")
									? result.path.slice(5)
									: result.path;
								const firstMatchLine = result.matches[0]?.line ?? undefined;
								return (
									<li key={result.path} className="px-3 py-2">
										<button
											type="button"
											onClick={() => {
												void handleSearchResultClick(result.path, firstMatchLine);
											}}
											className="w-full text-left text-slate-700 hover:text-slate-900 dark:text-gray-200 dark:hover:text-white"
										>
											<div className="font-mono text-xs uppercase tracking-wide text-indigo-300">
												{relativePath}
											</div>
											<div className="text-[11px] text-slate-500 dark:text-gray-400">
												{result.matches.length} match
												{result.matches.length === 1 ? "" : "es"}
											</div>
										</button>
										{result.matches.length > 0 ? (
											<ul className="mt-2 space-y-1 text-xs text-slate-600 dark:text-gray-300">
												{result.matches.map((match) => (
													<li key={`${result.path}:${match.line}:${match.preview}`}>
														<button
															type="button"
															onClick={() => {
																void handleSearchResultClick(result.path, match.line);
															}}
															className="w-full rounded border border-transparent px-2 py-1 text-left font-mono hover:border-indigo-600 hover:bg-slate-100 hover:text-slate-900 dark:hover:bg-[#111827] dark:hover:text-white"
														>
															<span className="text-indigo-300">L{match.line}:</span>{" "}
															{match.preview || "(no preview)"}
														</button>
													</li>
												))}
											</ul>
										) : null}
									</li>
								);
							})}
						</ul>
					) : searchPerformed ? (
						<div className="px-4 py-6 text-xs text-slate-600 dark:text-gray-400">
							No results found.
						</div>
					) : (
						<div className="px-4 py-6 text-xs text-slate-500 dark:text-gray-500">
							Enter a pattern and run a search to see matching files.
						</div>
					)}
				</div>
			</div>
		)
	);
});
