"use client";

import { ButtonBase, TextareaBase } from '@/components/ui/nativeBases';
import { SurfaceBase } from '@/components/ui/SurfaceBase';
import { Fragment, startTransition, useState, useEffect, useRef, useMemo } from "react";
import {
  MessageSquare,
  Send,
  Trash2,
  StopCircle,
  Info,
  Loader2,
  Tag as TagIcon,
  ChevronDown,
  ChevronsRight,
  ChevronUp,
} from "lucide-react";
import { useParams } from "next/navigation";
import {
  getSettings,
  getChatHistory,
  clearChatHistory,
  streamChatMessage,
  getUserMe,
  getTags,
} from "@/lib/api";
import { getCliOAuthStatus } from "@/lib/api/cliOauth";
import { AiAvailability, resolveAiAvailability } from "@/lib/aiAvailability";
import { isImeComposing } from "@/lib/imeComposition";
import { isAdministrator } from "@/lib/roles";
import { ChatMessage, CliOAuthStatus, RecordingId, Tag } from "@/types";
import Link from "next/link";
import ChatNotesProposal from "./ChatNotesProposal";
import MarkdownBubble from "./MarkdownBubble";
import { withoutCaptureMarkers } from "@/lib/notes/captureMarker";
import { useNotificationStore } from "@/lib/notificationStore";
import { useStickToBottom } from "@/lib/useStickToBottom";
import ConfirmationModal from "./ConfirmationModal";
import MultiSelect, { Option } from "@/components/ui/MultiSelect";
import IconButton from "@/components/ui/IconButton";

export default function ChatPanel({
  canEditNotes = false,
  notesBusy,
  notesRevision,
  onNotesUpdate,
  onCollapse,
  inFlight = false,
}: {
  /** Whether the reader may save the notes, and so accept notes proposed here. */
  canEditNotes?: boolean;
  /** Why no notes can be saved for now, as the start of a sentence. */
  notesBusy?: string | null;
  /** The revision of the notes the page shows. */
  notesRevision?: string;
  /** Reads the meeting again, for the notes as they are now. */
  onNotesUpdate?: () => unknown;
  /** Desktop side-column collapse; the mobile full-screen chat omits it. */
  onCollapse?: () => void;
  inFlight?: boolean;
}) {
  const params = useParams();
  const recordingId: RecordingId | null =
    typeof params?.id === "string"
      ? params.id
      : Array.isArray(params?.id)
        ? params.id[0] ?? null
        : null;
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [loadedHistoryRecordingId, setLoadedHistoryRecordingId] = useState<RecordingId | null>(null);
  const historyReady = loadedHistoryRecordingId === recordingId;
  const [inputValue, setInputValue] = useState("");
  const [isStreaming, setIsStreaming] = useState(false);
  const abortController = useRef<AbortController | null>(null);
  const generation = useRef(0);
  const optimisticId = useRef(-1);
  const [isClearModalOpen, setIsClearModalOpen] = useState(false);
  const messagesRef = useRef<HTMLDivElement>(null);
  const [messagesContent, setMessagesContent] = useState<HTMLDivElement | null>(null);
  const { follow: followNewMessages, release: releaseMessages } = useStickToBottom(messagesRef, messagesContent);
  const { addNotification } = useNotificationStore();
  // Read when a proposal arrives, which may be long after the question.
  const notesRevisionRef = useRef(notesRevision);
  useEffect(() => {
    notesRevisionRef.current = notesRevision;
  }, [notesRevision]);
  const [announcement, setAnnouncement] = useState("");

  const [isAdmin, setIsAdmin] = useState(false);
  // Optimistic until the settings load: a brief flash of a working composer
  // beats blocking a chat that is in fact configured.
  const [availability, setAvailability] = useState<AiAvailability>({
    available: true,
  });

  // Cross-Meeting Context State
  const [availableTags, setAvailableTags] = useState<Tag[]>([]);
  const [selectedTagIds, setSelectedTagIds] = useState<(number | string)[]>([]);
  const [showTagFilter, setShowTagFilter] = useState(false);

  // Resolve whether AI can answer at all, for either routing mode.
  useEffect(() => {
    let cancelled = false;

    const load = async () => {
      const [settings, user] = await Promise.all([getSettings(), getUserMe()]);
      if (cancelled) return;
      // Any administrator can choose the model in Settings > AI providers.
      setIsAdmin(isAdministrator(user));

      // Only users routed through their own subscription need the connection
      // status, so everyone else is spared the extra request.
      let cliStatus: CliOAuthStatus | null = null;
      if (settings.usage_model === "cli_oauth") {
        try {
          cliStatus = await getCliOAuthStatus();
        } catch (error) {
          // Fail open: a status endpoint blip must not block a chat that would
          // have worked.
          console.error(error);
          return;
        }
        if (cancelled) return;
      }

      setAvailability(resolveAiAvailability(settings, cliStatus));
    };

    load().catch(console.error);

    getTags().then(setAvailableTags).catch(console.error);

    return () => {
      cancelled = true;
    };
  }, []);

  const tagOptions: Option[] = useMemo(() => {
    return availableTags.map((tag) => ({
      value: tag.id,
      label: tag.name,
      color: tag.color,
    }));
  }, [availableTags]);

  // Load chat history
  useEffect(() => {
    let current = true;
    setLoadedHistoryRecordingId(null);
    setIsStreaming(false);
    if (recordingId) {
      setMessages([]);
      getChatHistory(recordingId).catch((error) => {
        console.error(error);
        return null;
      }).then((history) => {
        if (!current) return;
        // Each message builds an editor to draw its Markdown, so the page
        // draws the transcript, which arrives about now, before them.
        startTransition(() => {
          if (history) setMessages(history);
          setLoadedHistoryRecordingId(recordingId);
        });
      });
    } else {
      setMessages([]);
    }
    return () => {
      current = false;
      generation.current += 1;
      // Leaving the panel detaches its callbacks; only Stop cancels generation.
      abortController.current = null;
    };
  }, [recordingId]);

  // Another tab may have decided a proposal: its save shows here only as notes
  // that moved on, which would read as out of date. Asked once for each.
  const outrun = messages
    .filter(({ notes_proposal: proposal }) =>
      proposal?.status === "pending" && notesRevision !== undefined && proposal.base_revision !== notesRevision)
    .map((msg) => msg.id)
    .join();
  useEffect(() => {
    if (!recordingId || !outrun) return;
    let current = true;
    getChatHistory(recordingId).then((history) => {
      if (!current) return;
      const stored = new Map(history.map((msg) => [msg.id, msg.notes_proposal]));
      setMessages((prev) => prev.map((msg) =>
        msg.notes_proposal?.status === "pending" && stored.has(msg.id) ? { ...msg, notes_proposal: stored.get(msg.id) } : msg));
    }).catch(console.error);
    return () => {
      current = false;
    };
  }, [recordingId, outrun]);

  const replaceMessage = (id: number, change: Partial<ChatMessage>) =>
    setMessages((prev) => prev.map((msg) => (msg.id === id ? { ...msg, ...change } : msg)));

  const handleSend = async () => {
    if (!inputValue.trim() || !recordingId || isStreaming || !historyReady) return;
    const requestGeneration = ++generation.current;
    const isCurrent = () => generation.current === requestGeneration;

    const userMsg: ChatMessage = {
      // Local-only id for optimistic rendering; the server assigns the real
      // one when the message is persisted.
      id: optimisticId.current--,
      recording_id: recordingId,
      user_id: 0,
      role: "user",
      content: inputValue,
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
    };

    // Sending brings a reader who had scrolled up back to the conversation.
    followNewMessages();
    setMessages((prev) => [...prev, userMsg]);
    setInputValue("");
    setIsStreaming(true);
    setAnnouncement("");

    // Create placeholder for assistant message
    const assistantMsgId = optimisticId.current--;
    const assistantMsg: ChatMessage = {
      id: assistantMsgId,
      recording_id: recordingId,
      user_id: 0,
      role: "assistant",
      content: "",
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
    };

    setMessages((prev) => [...prev, assistantMsg]);

    const controller = streamChatMessage(
      recordingId,
      userMsg.content,
      (token) => {
        if (!isCurrent()) return;
        setMessages((prev) =>
          prev.map((msg) => {
            if (msg.id === assistantMsgId) {
              return { ...msg, content: msg.content + token };
            }
            return msg;
          }),
        );
      },
      () => {
        if (!isCurrent()) return;
        setIsStreaming(false);
        abortController.current = null;
      },
      (error) => {
        if (!isCurrent()) return;
        generation.current += 1;
        console.error("Chat error:", error);
        addNotification({ type: "error", message: error });
        setIsStreaming(false);
        abortController.current = null;
        setMessages((prev) =>
          prev.map((msg) => {
            if (msg.id === assistantMsgId) {
              return {
                ...msg,
                content: msg.content + `\n\n*[Error: ${error}]*`,
              };
            }
            return msg;
          }),
        );
      },
      selectedTagIds.length > 0 ? (selectedTagIds as number[]) : undefined,
      (messageId, proposal) => {
        if (!isCurrent()) return;
        const show = () => {
          replaceMessage(assistantMsgId, { id: messageId, notes_proposal: proposal });
          setAnnouncement("New meeting notes are proposed in the chat. They are not saved.");
        };
        // The page can be behind the notes this was written from. It reads
        // them first, or the proposal would look out of date.
        if (proposal.base_revision === notesRevisionRef.current) show();
        else void Promise.resolve(onNotesUpdate?.()).finally(show);
      },
    );
    abortController.current = controller;
  };

  const handleStop = () => {
    if (abortController.current) {
      generation.current += 1;
      abortController.current.abort();
      setIsStreaming(false);
      abortController.current = null;
      addNotification({ type: "info", message: "Generation stopped" });
    }
  };

  const handleClear = () => {
    if (!recordingId) return;
    setIsClearModalOpen(true);
  };

  const confirmClear = async () => {
    if (!recordingId) return;

    try {
      await clearChatHistory(recordingId);
      setMessages([]);
      addNotification({ type: "success", message: "Chat history cleared" });

        } catch (e: unknown) {
      console.error(e);
      addNotification({ type: "error", message: "Failed to clear chat" });
    } finally {
      setIsClearModalOpen(false);
    }
  };

  return (
    <aside
      data-ui-fill="inset"
      id="meeting-chat"
      data-ui="surface"
      data-ui-surface="pane"
      className="@container flex-1 min-w-0 bg-surface-inset h-full flex flex-col"
    >
      <SurfaceBase data-ui-fill="card" kind="pane" className="py-1 pl-3 pr-2 @min-[20rem]:pl-4 border-b border-surface-border flex justify-between items-center bg-surface-card">
        {/* A narrow column keeps the buttons: the title gives way first, and
            Context drops its word under 18rem, as the side tabs drop theirs. */}
        <h2 className="text-sm font-semibold text-foreground flex min-w-0 items-center gap-2">
          <MessageSquare className="w-4 h-4 shrink-0 text-action-text" />
          <span className="truncate">Chat</span>
        </h2>
        <div className="flex shrink-0 items-center gap-1">
          {recordingId && (
            <ButtonBase
              id="chat-context-toggle"
              onClick={() => setShowTagFilter(!showTagFilter)}
              // Its word is hidden on a phone and in a narrow column, where the icon alone shows.
              aria-label={selectedTagIds.length > 0
                ? `Context, ${selectedTagIds.length} tag${selectedTagIds.length === 1 ? "" : "s"} selected`
                : "Context"}
              aria-expanded={showTagFilter}
              className={`flex items-center gap-1 text-xs px-2 py-1.5 rounded-lg border transition-colors ${
                showTagFilter || selectedTagIds.length > 0
                  ? "bg-action-tint text-action-text border-action-border"
                  : "text-contrast-helper border-transparent hover:bg-surface-inset"
              }`}
            >
              <TagIcon aria-hidden="true" className="w-3.5 h-3.5" />
              <span className="hidden sm:@min-[18rem]:inline">Context</span>
              {selectedTagIds.length > 0 && (
                <span className="ml-0.5 bg-action-tint text-action-text text-[10px] px-1.5 rounded-pill">
                  {selectedTagIds.length}
                </span>
              )}
              {showTagFilter ? (
                <ChevronUp className="w-3 h-3" />
              ) : (
                <ChevronDown className="w-3 h-3" />
              )}
            </ButtonBase>
          )}
          {recordingId && messages.length > 0 && (
            <ButtonBase
              onClick={handleClear}
              className="text-contrast-icon-muted hover:text-status-danger-fg transition-colors p-1"
              title="Clear Chat"
            >
              <Trash2 className="w-4 h-4" />
            </ButtonBase>
          )}
          {onCollapse && (
            <IconButton
              size="sm"
              icon={<ChevronsRight />}
              aria-label="Collapse chat panel"
              title="Collapse chat panel"
              onClick={onCollapse}
            />
          )}
        </div>
      </SurfaceBase>

      {showTagFilter && recordingId && (
        <SurfaceBase data-ui-fill="card" kind="pane" className="px-4 py-3 bg-surface-card border-b border-surface-border animate-in slide-in-from-top-2">
          <label className="text-xs text-contrast-helper mb-1.5 block">
            Include context from related meetings with these tags:
          </label>
          <MultiSelect
            options={tagOptions}
            selected={selectedTagIds}
            onChange={setSelectedTagIds}
            placeholder="Select tags..."
          />
        </SurfaceBase>
      )}

      {inFlight && <p className="border-b border-surface-border px-4 py-2 text-xs text-contrast-helper">
        Answers use the transcript so far; wording and speakers may still change.
      </p>}

      <div
        ref={messagesRef}
        data-testid="chat-messages"
        className="relative flex-1 overflow-y-auto p-3 @min-[20rem]:p-4"
      >
        {!recordingId ? (
          // No opacity on these empty states: the helper token is pitched to
          // clear 4.5:1 on the card, and dimming the wrapper took the text
          // to 2.79:1. The icon carries the quieter look instead.
          <div className="h-full flex flex-col items-center justify-center text-center text-contrast-helper">
            <MessageSquare className="w-12 h-12 mb-4 text-contrast-icon-muted" aria-hidden="true" />
            <p className="text-sm">Select a meeting to start chatting.</p>
          </div>
        ) : !historyReady ? (
          <p className="text-sm text-contrast-helper" role="status">Loading chat history...</p>
        ) : messages.length === 0 ? (
          <div className="h-full flex flex-col items-center justify-center text-center text-contrast-helper">
            <Info className="w-12 h-12 mb-4 text-contrast-icon-muted" aria-hidden="true" />
            <p className="text-sm">
              Ask questions about the transcript, generate summaries, or draft
              emails.{canEditNotes && " Ask for a change to the notes and you see it before anything is saved."}
            </p>
          </div>
        ) : (
          <div
            ref={setMessagesContent}
            className="space-y-3 @min-[20rem]:space-y-4"
          >
            {messages.map((msg, index) => (
              <Fragment key={index}>
                <div className={`flex ${msg.role === "user" ? "justify-end" : "justify-start"}`}>
                  <SurfaceBase data-ui-fill={(msg.role === "user") ? "action" : "card"} data-ui-border={(msg.role === "user") ? undefined : "full"} kind="inset"
                    className={`max-w-[85%] rounded-surface-panel px-3 py-2 @min-[20rem]:px-4 @min-[20rem]:py-3 text-sm shadow-card ${
                      msg.role === "user"
                        ? "bg-action text-action-on rounded-tr-none"
                        : "bg-surface-card border border-surface-border text-foreground rounded-tl-none"
                    }`}
                  >
                    {msg.role === "user" ? (
                      <p className="whitespace-pre-wrap">{msg.content}</p>
                    ) : (
                      <div className="w-full">
                        {msg.content ? (
                          <>
                            <MarkdownBubble content={withoutCaptureMarkers(msg.content)} />
                            {isStreaming && index === messages.length - 1 && (
                              <span className="inline-block w-2 h-4 ml-1 bg-surface-card animate-pulse align-middle"></span>
                            )}
                          </>
                        ) : isStreaming && index === messages.length - 1 ? (
                          <div className="flex items-center gap-2 text-contrast-helper py-1">
                            <Loader2 className="w-4 h-4 animate-spin" />
                            <span className="text-xs">Thinking...</span>
                          </div>
                        ) : (
                          <p className="py-1 text-xs text-contrast-helper">No answer was written. Ask again.</p>
                        )}
                      </div>
                    )}
                  </SurfaceBase>
                </div>
                {msg.notes_proposal && recordingId && (
                  <ChatNotesProposal
                    recordingId={recordingId}
                    messageId={msg.id}
                    proposal={msg.notes_proposal}
                    canEdit={canEditNotes}
                    notesBusy={notesBusy}
                    notesRevision={notesRevision}
                    onDecided={(decided) => replaceMessage(msg.id, decided)}
                    onNotesUpdate={onNotesUpdate}
                    onExpand={releaseMessages}
                  />
                )}
              </Fragment>
            ))}
          </div>
        )}
      </div>

      <p role="status" className="sr-only">{announcement}</p>

      <SurfaceBase data-ui-fill="card" kind="pane" className="p-3 @min-[20rem]:p-4 border-t border-surface-border bg-surface-card relative">
        {!availability.available && (
          <SurfaceBase data-ui-fill="card" kind="pane" className="absolute inset-0 bg-surface-card z-20 flex items-center justify-center p-4 text-center">
            <div className="text-sm text-contrast-helper font-medium">
              {availability.reason === "subscription_disconnected" ? (
                // AI routing is per-user, so this link is right for admins and
                // non-admins alike.
                <p>
                  Chat is disabled. Your AI subscription is not connected.{" "}
                  <Link
                    href="/settings"
                    className="text-action-text hover:underline"
                  >
                    Reconnect it in Settings
                  </Link>
                  .
                </p>
              ) : isAdmin ? (
                <p>
                  Chat is disabled. Please{" "}
                  <Link
                    href="/settings"
                    className="text-action-text hover:underline"
                  >
                    configure an API key and select a model
                  </Link>
                  .
                </p>
              ) : (
                <p>Chat is disabled. Please contact your administrator.</p>
              )}
            </div>
          </SurfaceBase>
        )}
        <div className="relative">
          <TextareaBase
            data-ui-fill="inset"
            data-ui-border="full"
            value={inputValue}
            onChange={(e) => setInputValue(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !isImeComposing(e)) {
                e.preventDefault();
                handleSend();
              }
            }}
            placeholder={
              recordingId ? "Ask a question..." : "Select a meeting first..."
            }
            className="w-full bg-surface-inset border border-control-border rounded-xl pl-4 pr-12 py-3 h-12 @min-[20rem]:py-4 @min-[20rem]:h-14 text-sm focus:outline-none focus:ring-2 focus:ring-action focus:border-transparent resize-none max-h-32 flex items-center"
            disabled={!recordingId}
          />
          <div className="absolute right-2 top-1/2 -translate-y-1/2">
            {isStreaming ? (
              <ButtonBase
                data-ui-fill="status-danger"
                data-ui-hover="status-danger" chrome="action"
                onClick={handleStop}
                className="p-2 bg-status-danger-bg text-foreground rounded-lg hover:bg-status-danger-bg transition-colors shadow-card"
                title="Stop Generation"
              >
                <StopCircle aria-hidden="true" className="w-4 h-4" />
              </ButtonBase>
            ) : (
              <ButtonBase
                data-ui-fill="action"
                data-ui-hover="action-hover" chrome="action"
                onClick={handleSend}
                disabled={!recordingId || !inputValue.trim() || !historyReady}
                aria-label="Send message"
                title="Send message"
                className="p-2 bg-action text-action-on rounded-lg hover:bg-action-hover disabled:opacity-50 disabled:cursor-not-allowed transition-colors shadow-card"
              >
                <Send aria-hidden="true" className="w-4 h-4" />
              </ButtonBase>
            )}
          </div>
        </div>
        {recordingId && (
          <div className="text-[10px] text-contrast-icon-muted mt-2 text-center">
            AI can make mistakes. Check important info.
          </div>
        )}
      </SurfaceBase>

      <ConfirmationModal
        isOpen={isClearModalOpen}
        onClose={() => setIsClearModalOpen(false)}
        onConfirm={confirmClear}
        title="Clear Chat History"
        message={`Are you sure you want to clear the chat history? ${
          messages.some((msg) => msg.notes_proposal?.status === "pending")
            ? "Notes proposed here that you have not accepted are cleared with it. "
            : ""
        }This action cannot be undone.`}
        confirmText="Clear History"
        isDangerous={true}
      />
    </aside>
  );
}
