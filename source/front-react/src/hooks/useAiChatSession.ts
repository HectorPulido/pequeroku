import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { preferences } from "@/lib/preferences";
import { useAiChat } from "./useAiChat";

export type { ConnectionState } from "./useAiChat";

const TITLES_KEY = (containerId: string) => `ai:${containerId}:titles`;

const readTitles = (containerId: string): Record<number, string> => {
	if (typeof window === "undefined") return {};
	try {
		const raw = preferences.getItem(TITLES_KEY(containerId));
		const parsed = raw ? JSON.parse(raw) : null;
		if (!parsed || typeof parsed !== "object") return {};
		const titles: Record<number, string> = {};
		for (const [key, value] of Object.entries(parsed))
			if (Number.isSafeInteger(Number(key)) && typeof value === "string")
				titles[Number(key)] = value;
		return titles;
	} catch {
		return {};
	}
};

/** Chat composer, scroll position, conversation titles and edit-as-fork controls. */
export const useAiChatSession = (containerId: string) => {
	const chat = useAiChat(containerId);
	const { messages, ready, currentConversation, isSending, sendMessage, forkConversation } = chat;

	const [input, setInput] = useState("");
	// Conversations come from the backend as bare ids; auto-title each one from its
	// first user message and persist locally so the sidebar stays readable.
	const [conversationTitles, setConversationTitles] = useState<Record<number, string>>(() =>
		readTitles(containerId),
	);

	useEffect(() => {
		if (!ready || currentConversation === null) return;
		const first = messages.find((m) => m.role === "user" && m.content.trim());
		const title =
			first?.role === "user" ? first.content.trim().replace(/\s+/g, " ").slice(0, 48) : undefined;
		const live = new Set(chat.conversations);
		const next = { ...conversationTitles };
		let changed = next[currentConversation] !== title;
		if (title) next[currentConversation] = title;
		else delete next[currentConversation];
		for (const id of Object.keys(next)) {
			if (Number(id) !== currentConversation && !live.has(Number(id))) {
				delete next[Number(id)];
				changed = true;
			}
		}
		if (!changed) return;
		setConversationTitles(next);
		preferences.setItem(TITLES_KEY(containerId), JSON.stringify(next));
	}, [chat.conversations, messages, ready, currentConversation, conversationTitles, containerId]);
	// Bumped after a fork pre-fills the composer, to refocus + caret-to-end.
	const [composerFocus, setComposerFocus] = useState(0);
	const scrollerRef = useRef<HTMLDivElement | null>(null);

	const pinned = useRef(true);
	useEffect(() => {
		const el = scrollerRef.current;
		if (!el) return;
		const onScroll = () => {
			pinned.current = el.scrollHeight - el.scrollTop - el.clientHeight < 64;
		};
		el.addEventListener("scroll", onScroll);
		return () => el.removeEventListener("scroll", onScroll);
	}, []);
	// biome-ignore lint/correctness/useExhaustiveDependencies: reset the scroll target on conversation changes.
	useEffect(() => {
		pinned.current = true;
	}, [currentConversation]);
	// biome-ignore lint/correctness/useExhaustiveDependencies: follow new text only while the user is at the end.
	useEffect(() => {
		const el = scrollerRef.current;
		if (!el || !pinned.current) return;
		el.scrollTop = el.scrollHeight;
	}, [messages, isSending]);

	const handleSend = useCallback(() => {
		if (sendMessage(input)) {
			pinned.current = true;
			setInput("");
		}
	}, [input, sendMessage]);

	const handlePick = useCallback(
		(prompt: string) => {
			sendMessage(prompt);
		},
		[sendMessage],
	);

	// Fork at the edited user message: send its backend memory index when known
	// plus its user-bubble ordinal (always available as a fallback), then drop its
	// text in the composer and focus it to edit and re-send.
	const handleEditMessage = useCallback(
		(messageId: string, content: string, memoryIndex: number | undefined) => {
			let ordinal = -1;
			let found = false;
			for (const message of messages) {
				if (message.role !== "user") continue;
				ordinal += 1;
				if (message.id === messageId) {
					if (message.interrupted && ready) {
						setInput(content);
						setComposerFocus((n) => n + 1);
						return;
					}
					found = true;
					break;
				}
			}
			if (!found) return;
			if (!forkConversation({ index: memoryIndex, userOrdinal: ordinal })) return;
			setInput(content);
			setComposerFocus((n) => n + 1);
		},
		[messages, forkConversation, ready],
	);

	const canSend = useMemo(
		() => ready && input.trim().length > 0 && !isSending,
		[ready, input, isSending],
	);

	const lastMessage = messages[messages.length - 1];
	const showStandaloneThinking = isSending && (!lastMessage || lastMessage.role === "user");

	return {
		...chat,
		conversationTitles,
		input,
		setInput,
		composerFocus,
		scrollerRef,
		handleSend,
		handlePick,
		handleEditMessage,
		canSend,
		showStandaloneThinking,
	};
};
