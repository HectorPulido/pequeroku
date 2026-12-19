import { useCallback, useEffect, useRef, useState } from "react";
import { alertStore } from "@/lib/alertStore";
import { type ChatMessage, ChatTimeline, type ConnectionState } from "@/lib/chatTimeline";

export type * from "@/lib/chatTimeline";

type Phase = "offline" | "loading" | "ready" | "turn" | "cancelling" | "clear" | "action";

export function useAiChat(containerId: string) {
	const [messages, setMessages] = useState<ChatMessage[]>([]);
	const [connectionState, setConnectionState] = useState<ConnectionState>("idle");
	const [usesLeft, setUsesLeft] = useState<number | null>(null);
	const [conversations, setConversations] = useState<number[]>([]);
	const [currentConversation, setCurrentConversation] = useState<number | null>(null);
	const [phase, setPhase] = useState<Phase>("offline");
	const [attempt, retry] = useState(0);
	const socket = useRef<WebSocket | null>(null);
	const timeline = useRef(new ChatTimeline());
	const pending = useRef<Phase>("offline");
	const timeout = useRef<ReturnType<typeof setTimeout> | null>(null);

	// Guard synchronously against two dispatches in the same React render.
	const transition = useCallback((next: Phase) => {
		if (timeout.current !== null) clearTimeout(timeout.current);
		if (next === "action" || next === "clear" || next === "cancelling" || next === "loading") {
			timeout.current = setTimeout(() => {
				if (pending.current === next) socket.current?.close();
			}, 30000);
		}
		pending.current = next;
		setPhase(next);
	}, []);

	// biome-ignore lint/correctness/useExhaustiveDependencies: a manual retry replaces the socket for the same VM.
	useEffect(() => {
		if (!containerId) return;
		let raf: number | undefined;
		let swallowClear = false;
		let ws: WebSocket | undefined;
		const start = () => {
			const active = new WebSocket(
				`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/ai/${encodeURIComponent(containerId)}/`,
			);
			ws = active;
			socket.current = active;
			transition("loading");
			setConnectionState("connecting");
			timeline.current = new ChatTimeline();
			setMessages([]);
			setUsesLeft(null);
			setConversations([]);
			setCurrentConversation(null);

			const publish = () => {
				if (raf !== undefined) cancelAnimationFrame(raf);
				raf = undefined;
				setMessages(timeline.current.snapshot());
			};

			active.onmessage = (event) => {
				if (socket.current !== ws) return;
				let frame: Record<string, unknown>;
				try {
					frame = JSON.parse(event.data);
				} catch {
					return;
				}
				if (!frame || typeof frame !== "object") return;
				const stream = timeline.current;
				switch (frame.event) {
					case "connected":
						if (typeof frame.ai_uses_left_today === "number") setUsesLeft(frame.ai_uses_left_today);
						if (pending.current === "cancelling")
							stream.interrupt("Turn stopped. Already dispatched operations may still finish.");
						transition("ready");
						setConnectionState("connected");
						publish();
						return;
					case "memory_data":
						if (typeof frame.conversation === "number") setCurrentConversation(frame.conversation);
						return;
					case "conversations":
						if (Array.isArray(frame.conversations))
							setConversations(frame.conversations.filter((n) => Number.isSafeInteger(n) && n > 0));
						if (typeof frame.current === "number") setCurrentConversation(frame.current);
						if (pending.current === "action") transition("ready");
						publish();
						return;
					case "clear":
						swallowClear = pending.current === "clear";
						timeline.current = new ChatTimeline();
						publish();
						return;
					case "error":
						if (pending.current === "action" || pending.current === "clear") {
							swallowClear = false;
							transition("ready");
							alertStore.push({
								message:
									typeof frame.message === "string"
										? frame.message
										: "Conversation operation failed.",
								variant: "error",
							});
							return;
						}
						break;
				}
				if (swallowClear) {
					if (frame.event === "finish_text") {
						swallowClear = false;
						transition("ready");
					}
					return;
				}
				stream.apply(frame);
				if (raf === undefined) raf = requestAnimationFrame(publish);
			};

			active.onclose = () => {
				if (socket.current !== ws) return;
				socket.current = null;
				if (pending.current === "turn" || pending.current === "cancelling")
					timeline.current.interrupt("Connection lost. Check the saved history before retrying.");
				publish();
				transition("offline");
				setConnectionState("error");
			};
		};
		let cancelled = false;
		queueMicrotask(() => {
			if (!cancelled) start();
		});
		return () => {
			cancelled = true;
			if (!ws) return;
			socket.current = null;
			if (timeout.current !== null) clearTimeout(timeout.current);
			if (raf !== undefined) cancelAnimationFrame(raf);
			ws.onmessage = null;
			ws.onclose = null;
			ws.close();
		};
	}, [containerId, attempt, transition]);

	const dispatch = useCallback(
		(body: Record<string, unknown>, next: Phase) => {
			const ws = socket.current;
			if (
				!ws ||
				ws.readyState !== WebSocket.OPEN ||
				pending.current !== (next === "cancelling" ? "turn" : "ready")
			)
				return false;
			try {
				ws.send(JSON.stringify(body));
				transition(next);
				return true;
			} catch {
				alertStore.push({ message: "Unable to send the request.", variant: "error" });
				return false;
			}
		},
		[transition],
	);

	const sendMessage = useCallback(
		(text: string) => {
			const trimmed = text.trim();
			if (!trimmed) return false;
			if (trimmed.length > 6000 || [...trimmed].length > 3000) {
				alertStore.push({
					message: "Messages can contain up to 3,000 characters.",
					variant: "warning",
				});
				return false;
			}
			if (trimmed === "/clear") return dispatch({ text: trimmed }, "clear");
			if (usesLeft === 0) {
				alertStore.push({ message: "No AI uses left today.", variant: "warning" });
				return false;
			}
			if (!dispatch({ text: trimmed }, "turn")) return false;
			timeline.current.addUser(trimmed);
			setMessages(timeline.current.snapshot());
			return true;
		},
		[dispatch, usesLeft],
	);

	const forkConversation = useCallback(
		({ index, userOrdinal }: { index?: number; userOrdinal: number }) =>
			dispatch({ action: "fork_conversation", index, user_ordinal: userOrdinal }, "action"),
		[dispatch],
	);
	return {
		messages,
		usesLeft,
		connectionState,
		conversations,
		currentConversation,
		sendMessage,
		forkConversation,
		ready: phase === "ready",
		isSending: phase === "turn" || phase === "cancelling",
		cancelTurn: phase === "turn" ? () => dispatch({ action: "cancel" }, "cancelling") : undefined,
		reconnect: () => retry((n) => n + 1),
		newConversation: () => dispatch({ action: "new_conversation" }, "action"),
		switchConversation: (id: number) => dispatch({ action: "switch_conversation", id }, "action"),
		deleteConversation: (id: number) => dispatch({ action: "delete_conversation", id }, "action"),
	};
}
