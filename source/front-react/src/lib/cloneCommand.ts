// Keep repository and subdirectory names as positional data in both shells.
const quote = (value: string) => `'${value.replaceAll("'", "'\\''")}'`;

export function buildCloneCommand(repo: string, basePath: string, clean: boolean) {
	const subdirectory = basePath.trim().replace(/^\/+|\/+$/g, "") || ".";
	if (!repo.trim() || /[\r\n\0]/.test(repo + basePath) || subdirectory.split("/").includes("..")) {
		throw new Error("Choose a repository and a subdirectory inside it.");
	}
	const script = [
		"set -euo pipefail",
		"tmp=$(mktemp -d)",
		"trap 'rm -rf -- \"$tmp\"' EXIT",
		'git clone -- "$1" "$tmp/repo"',
		'root=$(cd -P -- "$tmp/repo" && pwd -P)',
		'src=$(cd -P -- "$root/$2" && pwd -P)',
		'[[ "$src" == "$root" || "$src" == "$root/"* ]]',
		"shopt -s dotglob nullglob",
		'files=("$src"/*)',
		`(( \${#files[@]} > 0 ))`,
		"mkdir -p /app",
		...(clean
			? [
					"find /app -mindepth 1 -maxdepth 1 ! -name readme.txt ! -name config.json -exec rm -rf -- {} +",
				]
			: []),
		`mv -- "\${files[@]}" /app/`,
	].join("; ");
	return `bash -lc ${quote(script)} -- ${quote(repo.trim())} ${quote(subdirectory)}`;
}
