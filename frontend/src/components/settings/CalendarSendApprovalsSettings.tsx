"use client";

import { useCallback, useEffect, useState, type ReactNode } from "react";
import { Loader2 } from "lucide-react";

import Button from "@/components/ui/Button";
import {
  approveCalendarSendApproval,
  declineCalendarSendApproval,
  getCalendarSendApprovals,
} from "@/lib/api";
import {
  RECIPIENT_KINDS,
  SEND_APPROVALS_CARD_ID,
  SEND_APPROVAL_KINDS,
  answerChange,
  approvalTitle,
  changedFields,
  eventWhen,
  sendApprovalToastId,
} from "@/lib/calendarSendApprovals";
import { cn } from "@/lib/cn";
import { chosenName, connectedAppInline, connectedAppSubject } from "@/lib/connectedAppIdentity";
import { getErrorMessage } from "@/lib/errors";
import { useNotificationStore } from "@/lib/notificationStore";
import { useServiceStatusStore } from "@/lib/serviceStatusStore";
import { formatTimeZoneDayTime } from "@/lib/timezone";
import { useUserTimeZone } from "@/lib/useUserTimeZone";
import type { CalendarSendApproval, CalendarSendApprovalStatus } from "@/types";

import SettingsBlock from "./SettingsBlock";
import SettingsCallout from "./SettingsCallout";
import SettingsCard from "./SettingsCard";
import SettingsStatusBadge, { type SettingsStatusBadgeTone } from "./SettingsStatusBadge";

const PAGE_SIZE = 20;

const STATUSES: Record<CalendarSendApprovalStatus, { label: string; tone: SettingsStatusBadgeTone }> = {
  pending_approval: { label: "Waiting for you", tone: "warning" },
  sending: { label: "Sending", tone: "info" },
  sent: { label: "Sent", tone: "success" },
  failed: { label: "Not sent", tone: "error" },
  declined: { label: "Declined", tone: "neutral" },
  expired: { label: "Expired", tone: "neutral" },
};

type Decision = "approve" | "decline";

function when(value: string | null | undefined, timeZone: string): string {
  return value ? formatTimeZoneDayTime(new Date(value), timeZone) : "";
}

// Beside an invitation "Decline" would read as turning the meeting down.
function statusOf(approval: CalendarSendApproval) {
  const status = STATUSES[approval.status] ?? STATUSES.expired;
  return approval.status === "declined" && approval.action === "respond"
    ? { ...status, label: "Not approved" }
    : status;
}

/** Text an assistant wrote. React escapes it, so its markup shows as written. */
function WrittenText({ children, scrolls }: { children: string; scrolls?: boolean }) {
  return (
    <p
      className={cn(
        "whitespace-pre-wrap break-words rounded-surface-subtle bg-surface-inset px-3 py-2 text-sm text-foreground",
        scrolls && "relative max-h-48 overflow-auto",
      )}
    >
      {children}
    </p>
  );
}

function AnswerFields({ approval }: { approval: CalendarSendApproval }) {
  const { answer, current } = answerChange(approval);
  return (
    <>
      <Field label="Your answer">
        {answer}
        <span className="block text-xs contrast-helper">
          The invitation stays &ldquo;{current}&rdquo; until you approve.
        </span>
      </Field>
      <Field label="Note">
        <WrittenText>{approval.note ?? ""}</WrittenText>
      </Field>
    </>
  );
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <>
      <dt className="text-xs font-medium contrast-helper @md:pt-0.5">{label}</dt>
      <dd className="min-w-0 break-words text-sm text-foreground">{children}</dd>
    </>
  );
}

function PendingRequest({
  approval,
  timeZone,
  busy,
  onDecide,
}: {
  approval: CalendarSendApproval;
  timeZone: string;
  busy: Decision | null;
  onDecide: (approval: CalendarSendApproval, decision: Decision) => void;
}) {
  const event = approval.event;
  const changes = changedFields(approval);
  const description = event?.description?.trim();
  const chosen = chosenName(approval);
  const headingId = `send-approval-${approval.id}-title`;
  const isAnswer = approval.action === "respond";

  return (
    <SettingsBlock className="space-y-3">
      <article aria-labelledby={headingId} className="space-y-3">
        <div className="flex flex-wrap items-center gap-2">
          <SettingsStatusBadge tone="info">{SEND_APPROVAL_KINDS[approval.action]}</SettingsStatusBadge>
          <h3 id={headingId} className="min-w-0 break-words text-sm font-semibold text-foreground">
            {approvalTitle(approval)}
          </h3>
        </div>

        <dl className="grid grid-cols-1 gap-x-4 gap-y-1.5 @md:grid-cols-[8rem_minmax(0,1fr)] @md:gap-y-2">
          <Field label="When">{eventWhen(event, timeZone)}</Field>
          <Field label="Calendar">{approval.calendar_name || "Unknown calendar"}</Field>
          <Field label="Sends from">{approval.sends_from || "The calendar's own address"}</Field>
          <Field label={`To (${approval.recipients.length})`}>
            <ul className="relative max-h-48 space-y-1 overflow-auto">
              {approval.recipients.map((recipient) => (
                <li key={`${recipient.email}-${recipient.kind}`} className="break-words">
                  {recipient.name && recipient.name !== recipient.email ? (
                    <>
                      <bdi>{recipient.name}</bdi> <span className="contrast-helper">&lt;{recipient.email}&gt;</span>
                    </>
                  ) : (
                    recipient.email
                  )}
                  <span className="contrast-helper"> · {RECIPIENT_KINDS[recipient.kind]}</span>
                </li>
              ))}
            </ul>
          </Field>
          {changes.length > 0 && <Field label="Changes">{changes.join(", ")}</Field>}
          {event?.location && <Field label="Location">{event.location}</Field>}
          {isAnswer ? (
            <AnswerFields approval={approval} />
          ) : (
            <Field label="Description">
              {description ? (
                <WrittenText scrolls>{description}</WrittenText>
              ) : (
                <span className="contrast-helper">None</span>
              )}
            </Field>
          )}
          <Field label="Asked by">
            {connectedAppSubject(approval)}, {when(approval.created_at, timeZone)}
            {chosen && (
              <span className="block text-xs contrast-helper">
                It gave its name as &ldquo;{chosen}&rdquo;, which any app can choose.
              </span>
            )}
          </Field>
          <Field label="Expires">{when(approval.expires_at, timeZone)}</Field>
        </dl>

        {approval.warnings.length > 0 && (
          <ul className="space-y-1 text-xs contrast-helper">
            {approval.warnings.map((warning) => (
              <li key={warning}>{warning}</li>
            ))}
          </ul>
        )}

        <div className="flex flex-wrap gap-2">
          <Button
            variant="primary"
            loading={busy === "approve"}
            disabled={busy !== null}
            onClick={() => onDecide(approval, "approve")}
            aria-describedby={headingId}
          >
            Approve
          </Button>
          <Button
            variant="secondary"
            loading={busy === "decline"}
            disabled={busy !== null}
            onClick={() => onDecide(approval, "decline")}
            aria-describedby={headingId}
          >
            {isAnswer ? "Don't send" : "Decline"}
          </Button>
        </div>
      </article>
    </SettingsBlock>
  );
}

function HistoryRow({ approval, timeZone }: { approval: CalendarSendApproval; timeZone: string }) {
  const status = statusOf(approval);
  const decided = approval.completed_at || approval.decided_at || approval.expires_at;
  return (
    <li className="flex flex-col gap-1 py-3 text-sm">
      <p className="flex flex-wrap items-center gap-2 text-foreground">
        <span className="min-w-0 break-words font-medium">
          {SEND_APPROVAL_KINDS[approval.action]}: {approvalTitle(approval)}
        </span>
        <SettingsStatusBadge tone={status.tone}>{status.label}</SettingsStatusBadge>
      </p>
      <p className="text-xs contrast-helper">
        {[
          when(decided, timeZone),
          connectedAppInline(approval),
          approval.calendar_name,
          `${approval.recipients.length} ${approval.recipients.length === 1 ? "recipient" : "recipients"}`,
        ]
          .filter(Boolean)
          .join(" · ")}
      </p>
      {approval.status === "failed" && approval.error_message && (
        <p className="text-xs contrast-helper">Reason: {approval.error_message}</p>
      )}
      {approval.status === "sent" && approval.result_summary && (
        <p className="text-xs contrast-helper">{approval.result_summary}</p>
      )}
    </li>
  );
}

/**
 * The calendar sends assistants asked for that email people. Each waits here
 * for the user to approve or decline it, for 24 hours; decided and expired ones
 * stay listed for 30 days.
 */
export default function CalendarSendApprovalsSettings() {
  const [items, setItems] = useState<CalendarSendApproval[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<{ id: number; decision: Decision } | null>(null);
  const timeZone = useUserTimeZone();
  // The health poll names waiting requests, so a new one appears here too.
  const pendingKey = useServiceStatusStore((state) => state.pendingSendApprovalIds.join(","));
  const addNotification = useNotificationStore((state) => state.addNotification);
  const dismissToast = useNotificationStore((state) => state.dismissToast);

  const load = useCallback(async (skip: number) => {
    setLoading(true);
    setError(null);
    try {
      const page = await getCalendarSendApprovals({ skip, limit: PAGE_SIZE });
      setItems((current) => (skip === 0 ? page.items : [...current, ...page.items]));
      setTotal(page.total);
    } catch (caught: unknown) {
      setError(getErrorMessage(caught, "Could not load the sends waiting for approval."));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load(0);
  }, [load, pendingKey]);

  const decide = async (approval: CalendarSendApproval, decision: Decision) => {
    setBusy({ id: approval.id, decision });
    try {
      const decided =
        decision === "approve"
          ? await approveCalendarSendApproval(approval.id)
          : await declineCalendarSendApproval(approval.id);
      setItems((current) => current.map((item) => (item.id === decided.id ? decided : item)));
      dismissToast(sendApprovalToastId(approval.id));
      const title = approvalTitle(decided);
      if (decided.status === "sent") {
        addNotification({ type: "success", message: `Sent: “${title}”.` });
      } else if (decided.status === "declined") {
        const message =
          decided.action === "respond"
            ? `Not sent. The invitation to “${title}” keeps its present answer.`
            : `Declined “${title}”. Nothing was sent.`;
        addNotification({ type: "info", message });
      } else {
        addNotification({
          type: "error",
          message: `“${title}” was not sent. ${decided.error_message ?? ""}`.trim(),
        });
      }
    } catch (caught: unknown) {
      addNotification({
        type: "error",
        message: getErrorMessage(caught, "Could not record that decision."),
      });
      void load(0);
    } finally {
      setBusy(null);
      void useServiceStatusStore.getState().refreshHealth();
    }
  };

  const pending = items.filter((item) => item.status === "pending_approval");
  const history = items.filter((item) => item.status !== "pending_approval");

  return (
    <SettingsCard
      id={SEND_APPROVALS_CARD_ID}
      title="Pending approvals"
      badge={
        pending.length > 0 ? (
          <SettingsStatusBadge tone="warning">{pending.length} waiting</SettingsStatusBadge>
        ) : undefined
      }
      description="When an assistant asks to send calendar mail, it waits here for you. Nothing is changed or sent until you approve it, and a request you leave expires after 24 hours. Decided and expired requests stay listed for 30 days."
    >
      {error && (
        <SettingsBlock>
          <div role="alert">
            <SettingsCallout tone="error" message={error} />
          </div>
        </SettingsBlock>
      )}

      {!error && !loading && items.length === 0 && (
        <SettingsBlock>
          <p className="text-sm contrast-helper">Nothing is waiting for your approval.</p>
        </SettingsBlock>
      )}

      {pending.map((approval) => (
        <PendingRequest
          key={approval.id}
          approval={approval}
          timeZone={timeZone}
          busy={busy?.id === approval.id ? busy.decision : null}
          onDecide={(item, decision) => void decide(item, decision)}
        />
      ))}

      {history.length > 0 && (
        <SettingsBlock label="Earlier requests">
          <ul className="divide-y divide-surface-divider border-y settings-divider">
            {history.map((approval) => (
              <HistoryRow key={approval.id} approval={approval} timeZone={timeZone} />
            ))}
          </ul>
        </SettingsBlock>
      )}

      {(loading || items.length < total) && (
        <SettingsBlock>
          {loading ? (
            <span className="inline-flex items-center gap-2 text-sm contrast-helper">
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
              Loading requests...
            </span>
          ) : (
            <Button variant="secondary" onClick={() => void load(items.length)}>
              Show older requests
            </Button>
          )}
        </SettingsBlock>
      )}
    </SettingsCard>
  );
}
