import { connectedAppInline } from "@/lib/connectedAppIdentity";
import { formatTimeZoneDay, formatTimeZoneDayTime, formatTimeZoneLocale } from "@/lib/timezone";
import type {
  CalendarSendApproval,
  CalendarSendApprovalEvent,
  CalendarSendApprovalRecipient,
} from "@/types";

/**
 * Words and places for the calendar sends that wait for the user's approval,
 * shared by the notification that announces one and the list that decides it.
 */

/** The Pending approvals card, and where a notification's Review goes. */
export const SEND_APPROVALS_CARD_ID = "integrations-send-approvals";
export const SEND_APPROVALS_PATH = "/settings/integrations";
export const SEND_APPROVALS_HREF = `${SEND_APPROVALS_PATH}#${SEND_APPROVALS_CARD_ID}`;

export const sendApprovalToastId = (id: number): string => `calendar-send-approval-${id}`;

/** What kind of write the request is, as its badge says it. */
export const SEND_APPROVAL_KINDS: Record<CalendarSendApproval["action"], string> = {
  create: "New invitation",
  update: "Update",
  cancel: "Cancellation",
  respond: "Answer to invitation",
};

const KIND_PHRASES: Record<CalendarSendApproval["action"], string> = {
  create: "an invitation to",
  update: "an update to",
  cancel: "a cancellation of",
  respond: "your answer and a note about",
};

export const RECIPIENT_KINDS: Record<CalendarSendApprovalRecipient["kind"], string> = {
  invitation: "Invitation",
  update: "Update",
  cancellation: "Cancellation",
  reply: "Reply",
};

const NOT_ANSWERED = "Not answered";

const ANSWERS: Record<string, string> = {
  accepted: "Accepted",
  tentative: "Tentative",
  declined: "Declined",
};

/** The answer a held reply would give, and the one the invitation keeps until then. */
export function answerChange(approval: CalendarSendApproval): { answer: string; current: string } {
  const change = approval.changes.find((item) => item.field === "my_response");
  const name = (value: unknown) => ANSWERS[String(value)] ?? NOT_ANSWERED;
  return { answer: name(change?.after), current: name(change?.before) };
}

function whom(recipients: CalendarSendApprovalRecipient[]): string {
  if (recipients.length === 1) {
    return recipients[0].name || recipients[0].email;
  }
  return `${recipients.length} people`;
}

export function approvalTitle(approval: CalendarSendApproval): string {
  return approval.event?.title || approval.title || "Untitled event";
}

/**
 * One sentence for the notification: who asked, whom it emails, about what.
 * Only a verified app is named; any other is described, with the name it chose.
 */
export function describeSendApproval(approval: CalendarSendApproval): string {
  const asker = connectedAppInline(approval);
  return (
    `${asker} wants to email ${whom(approval.recipients)} ` +
    `${KIND_PHRASES[approval.action]} “${approvalTitle(approval)}”. ` +
    "Nothing is sent until you approve it."
  );
}

function instant(value: string | null | undefined): Date | null {
  if (!value) {
    return null;
  }
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

function day(value: string | null | undefined): string | null {
  // A bare date is a calendar day, not an instant: read it at noon UTC so no
  // zone moves it to the day before.
  const parsed = value ? instant(`${value}T12:00:00Z`) : null;
  return parsed ? formatTimeZoneDay(parsed, "UTC") : null;
}

/** When the event is, in the user's time zone; an all-day event by its days. */
export function eventWhen(event: CalendarSendApprovalEvent | null | undefined, timeZone: string): string {
  if (!event) {
    return "Unknown";
  }
  if (event.is_all_day) {
    const first = day(event.start?.date);
    const last = day(event.last_date ?? event.start?.date);
    if (!first) {
      return "All day";
    }
    return last && last !== first ? `${first} to ${last}, all day` : `${first}, all day`;
  }
  const start = instant(event.start?.date_time);
  const end = instant(event.end?.date_time);
  if (!start) {
    return "Unknown";
  }
  const from = formatTimeZoneDayTime(start, timeZone);
  if (!end) {
    return from;
  }
  const sameDay = formatTimeZoneDay(start, timeZone) === formatTimeZoneDay(end, timeZone);
  const to = sameDay
    ? formatTimeZoneLocale(end, timeZone, "time", { hour: "2-digit", minute: "2-digit", hour12: false }, "en-GB")
    : formatTimeZoneDayTime(end, timeZone);
  return `${from} to ${to}`;
}

const FIELD_NAMES: Record<string, string> = {
  title: "title",
  start: "start",
  end: "end",
  description: "description",
  location: "location",
  meeting_url: "meeting link",
  all_day: "all day",
  time_zone: "time zone",
  status: "hold or confirmed",
  show_as: "busy or free",
  recurrence: "recurrence",
  attendees: "attendees",
};

/** What an update changes, by field name, for the list. */
export function changedFields(approval: CalendarSendApproval): string[] {
  const names = approval.changes
    .map((change) => FIELD_NAMES[change.field])
    .filter((name): name is string => Boolean(name));
  return Array.from(new Set(names));
}
