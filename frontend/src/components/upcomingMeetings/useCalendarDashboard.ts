import { useEffect, useMemo, useState } from "react";
import {
  addMonths,
  eachDayOfInterval,
  endOfMonth,
  endOfWeek,
  format,
  isSameDay,
  isSameMonth,
  startOfDay,
  startOfMonth,
  startOfWeek,
} from "date-fns";

import { getCalendarDashboardSummary } from "@/lib/api";
import {
  DEFAULT_TIME_ZONE,
  getUserTimeZone,
  toTimeZoneDate,
} from "@/lib/timezone";
import { isRecordingUnderWay, pollWhileVisible } from "@/lib/visiblePoll";
import { CalendarDashboardSummary } from "@/types";

import {
  AgendaMode,
  DayTimelineDayState,
  buildDayTimeline,
  buildFooterText,
  buildMonthAgendaItems,
  buildNextEventHelper,
  eventOccursOnDay,
  getDayMarkerColours,
  recordingOccursOnDay,
  splitMonthAgendaItems,
} from "./calendarUtils";

const recordingStates = (summary: CalendarDashboardSummary) =>
  summary.recording_items
    .map(({ id, status, client_status }) => `${id}:${status}/${client_status ?? ""}`)
    .sort()
    .join("|");

/**
 * Whether a recording appeared, disappeared or changed state between two
 * reads, as when a meeting starts elsewhere or processing finishes.
 */
const recordingStateChanged = (before: CalendarDashboardSummary, after: CalendarDashboardSummary) =>
  recordingStates(before) !== recordingStates(after);

/**
 * The calendar dashboard's entire state, fetch included.
 *
 * The month grid and the agenda are separate modules but a single subsystem:
 * they share one month summary, one selected day and one clock. The hook is
 * therefore called once by the dashboard and its return value handed to both,
 * rather than called by each of them, which would double the request.
 */
export function useCalendarDashboard() {
  const [now, setNow] = useState<Date>(() => new Date());
  const [timeZone, setTimeZone] = useState(DEFAULT_TIME_ZONE);
  const [timeZoneReady, setTimeZoneReady] = useState(false);
  const [viewedMonth, setViewedMonth] = useState<Date>(() =>
    startOfMonth(toTimeZoneDate(new Date(), DEFAULT_TIME_ZONE)),
  );
  // The agenda opens on today rather than on the month list: the live day
  // timeline is the thing a dashboard is for, and the month list is one click
  // away on the module's own header.
  const [agendaMode, setAgendaMode] = useState<AgendaMode>("day");
  const [selectedDay, setSelectedDay] = useState<Date | null>(() =>
    startOfDay(toTimeZoneDate(new Date(), DEFAULT_TIME_ZONE)),
  );
  const [summary, setSummary] = useState<CalendarDashboardSummary | null>(null);
  const [calendarLoading, setCalendarLoading] = useState(true);
  const [calendarRefreshing, setCalendarRefreshing] = useState(false);
  const [calendarError, setCalendarError] = useState<string | null>(null);
  const [initialisedView, setInitialisedView] = useState(false);
  const [showPastAgendaItems, setShowPastAgendaItems] = useState(false);

  useEffect(() => {
    let cancelled = false;

    void getUserTimeZone().then((resolvedTimeZone) => {
      if (!cancelled) {
        setTimeZone(resolvedTimeZone);
        setTimeZoneReady(true);
      }
    });

    return () => {
      cancelled = true;
    };
  }, []);

  const activeTimeZone = summary?.timezone || timeZone;
  const zonedNow = useMemo(() => toTimeZoneDate(now, activeTimeZone), [now, activeTimeZone]);
  const currentDay = useMemo(() => startOfDay(zonedNow), [zonedNow]);

  useEffect(() => {
    const updateNow = () => {
      setNow(new Date());
    };

    updateNow();
    const interval = window.setInterval(updateNow, 30000);

    return () => {
      window.clearInterval(interval);
    };
  }, []);

  useEffect(() => {
    if (!timeZoneReady || initialisedView) {
      return;
    }

    setViewedMonth(startOfMonth(currentDay));
    setSelectedDay(currentDay);
    setInitialisedView(true);
  }, [currentDay, initialisedView, timeZoneReady]);

  const viewedMonthKey = format(viewedMonth, "yyyy-MM");

  useEffect(() => {
    setShowPastAgendaItems(false);
  }, [viewedMonthKey]);

  useEffect(() => {
    if (!timeZoneReady) {
      return;
    }

    setSelectedDay((currentSelectedDay) => {
      if (currentSelectedDay && isSameMonth(currentSelectedDay, viewedMonth)) {
        return currentSelectedDay;
      }
      if (isSameMonth(viewedMonth, zonedNow)) {
        return currentDay;
      }
      return startOfMonth(viewedMonth);
    });
  }, [currentDay, timeZoneReady, viewedMonth, zonedNow]);

  useEffect(() => {
    if (!timeZoneReady) {
      return;
    }

    let active = true;
    let lastRead: CalendarDashboardSummary | null = null;

    const loadSummary = async (preserveContent = false) => {
      if (active) {
        if (preserveContent) {
          setCalendarRefreshing(true);
        } else {
          setCalendarLoading(true);
          setCalendarError(null);
        }
      }

      try {
        const response = await getCalendarDashboardSummary(viewedMonthKey, activeTimeZone);
        if (!active) {
          return;
        }
        // Processing finishes on the server. This poll is the dashboard's only
        // one, so it tells the other modules (recent meetings, processing)
        // when a recording appears, goes or moves on; none of them polls itself, and
        // nothing that listens triggers this read, so it cannot loop.
        if (lastRead && recordingStateChanged(lastRead, response)) {
          window.dispatchEvent(new CustomEvent("recording-updated", { detail: {} }));
        }
        lastRead = response;
        setSummary(response);
      } catch {
        if (!active) {
          return;
        }
        if (!preserveContent) {
          setCalendarError("Unable to load calendar data.");
        }
      } finally {
        if (active) {
          if (preserveContent) {
            setCalendarRefreshing(false);
          } else {
            setCalendarLoading(false);
          }
        }
      }
    };

    void loadSummary();
    const stopPolling = pollWhileVisible(
      () => void loadSummary(true),
      60000,
      () => lastRead?.recording_items.some(isRecordingUnderWay) ?? false,
    );

    return () => {
      active = false;
      stopPolling();
    };
  }, [activeTimeZone, timeZoneReady, viewedMonthKey]);

  const monthDays = useMemo(
    () =>
      eachDayOfInterval({
        start: startOfWeek(startOfMonth(viewedMonth), { weekStartsOn: 1 }),
        end: endOfWeek(endOfMonth(viewedMonth), { weekStartsOn: 1 }),
      }),
    [viewedMonth],
  );
  const isViewingCurrentMonth = isSameMonth(viewedMonth, zonedNow);
  const viewedMonthLabel = format(viewedMonth, "MMMM yyyy");
  const monthEvents = useMemo(() => summary?.agenda_items ?? [], [summary]);
  const monthRecordings = useMemo(() => summary?.recording_items ?? [], [summary]);
  const dayMarkerColours = useMemo(() => {
    const coloursByDay = new Map<string, string[]>();

    monthDays.forEach((day) => {
      const dayKey = format(day, "yyyy-MM-dd");
      const dayColours = getDayMarkerColours(monthEvents, monthRecordings, day, activeTimeZone);

      if (dayColours.length) {
        coloursByDay.set(dayKey, dayColours);
      }
    });

    return coloursByDay;
  }, [activeTimeZone, monthDays, monthEvents, monthRecordings]);
  const nextEventHelper = useMemo(
    () => buildNextEventHelper(summary, now, activeTimeZone),
    [activeTimeZone, now, summary],
  );
  const footerText = useMemo(
    () => buildFooterText(summary, viewedMonthLabel, calendarError),
    [summary, viewedMonthLabel, calendarError],
  );
  const monthAgendaItems = useMemo(
    () => buildMonthAgendaItems(monthEvents, monthRecordings),
    [monthEvents, monthRecordings],
  );
  const monthHasContent = monthEvents.length > 0 || monthRecordings.length > 0;
  const monthAgendaSplit = useMemo(
    () => splitMonthAgendaItems(monthAgendaItems, now),
    [monthAgendaItems, now],
  );
  const isViewingPastMonth =
    viewedMonth.getTime() < startOfMonth(currentDay).getTime();
  const agendaShowsPastItems = showPastAgendaItems || isViewingPastMonth;
  const canTogglePastAgendaItems =
    !isViewingPastMonth && monthAgendaSplit.pastItems.length > 0;
  const selectedDayEvents = useMemo(() => {
    if (!selectedDay) {
      return [];
    }
    return monthEvents.filter((event) => eventOccursOnDay(event, selectedDay, activeTimeZone));
  }, [activeTimeZone, monthEvents, selectedDay]);
  const selectedDayRecordings = useMemo(() => {
    if (!selectedDay) {
      return [];
    }
    return monthRecordings.filter((recording) => recordingOccursOnDay(recording, selectedDay, activeTimeZone));
  }, [activeTimeZone, monthRecordings, selectedDay]);
  const selectedDayHasContent = selectedDayEvents.length > 0 || selectedDayRecordings.length > 0;
  const selectedDayLabel = selectedDay ? format(selectedDay, "EEEE d MMMM") : null;
  const selectedDayState = useMemo<DayTimelineDayState | null>(() => {
    if (!selectedDay) {
      return null;
    }

    if (isSameDay(selectedDay, currentDay)) {
      return "today";
    }

    return selectedDay.getTime() < currentDay.getTime() ? "past" : "future";
  }, [currentDay, selectedDay]);
  const selectedDayTimeline = useMemo(
    () => buildDayTimeline(selectedDayEvents, selectedDay, now, activeTimeZone, selectedDayState),
    [activeTimeZone, now, selectedDay, selectedDayEvents, selectedDayState],
  );
  const mobileNowDividerIndex = useMemo(() => {
    if (selectedDayState !== "today" || !selectedDayTimeline?.timedEvents.length) {
      return null;
    }

    const firstLiveEventIndex = selectedDayTimeline.timedEvents.findIndex((event) => event.status === "live");
    if (firstLiveEventIndex >= 0) {
      return firstLiveEventIndex;
    }

    const firstUpcomingEventIndex = selectedDayTimeline.timedEvents.findIndex((event) => event.status === "upcoming");
    return firstUpcomingEventIndex >= 0
      ? firstUpcomingEventIndex
      : selectedDayTimeline.timedEvents.length;
  }, [selectedDayState, selectedDayTimeline]);
  const isViewingToday = Boolean(
    selectedDay && isViewingCurrentMonth && isSameDay(selectedDay, currentDay),
  );

  const handleJumpToToday = () => {
    const currentDate = new Date();
    const currentZonedDate = startOfDay(toTimeZoneDate(currentDate, activeTimeZone));
    setNow(currentDate);
    setViewedMonth(startOfMonth(currentZonedDate));
    setSelectedDay(currentZonedDate);
    setAgendaMode("day");
  };

  // Picking a day in the month grid is what puts the agenda into day mode.
  // The grid is the agenda's control, which is why neither module carries a
  // view switch of its own.
  const handleSelectDay = (day: Date) => {
    setSelectedDay(startOfDay(day));
    setAgendaMode("day");
  };

  const handleShowMonthAgenda = () => setAgendaMode("month");

  const handlePreviousMonth = () =>
    setViewedMonth((currentMonth) => addMonths(currentMonth, -1));
  const handleNextMonth = () =>
    setViewedMonth((currentMonth) => addMonths(currentMonth, 1));
  const handleTogglePastAgendaItems = () =>
    setShowPastAgendaItems((currentValue) => !currentValue);

  return {
    now,
    activeTimeZone,
    viewedMonth,
    agendaMode,
    selectedDay,
    calendarLoading,
    calendarRefreshing,
    currentDay,
    monthDays,
    viewedMonthLabel,
    dayMarkerColours,
    nextEventHelper,
    footerText,
    monthHasContent,
    agendaPastItems: monthAgendaSplit.pastItems,
    agendaUpcomingItems: monthAgendaSplit.upcomingItems,
    agendaShowsPastItems,
    canTogglePastAgendaItems,
    handleTogglePastAgendaItems,
    selectedDayEvents,
    selectedDayRecordings,
    selectedDayHasContent,
    selectedDayLabel,
    selectedDayState,
    selectedDayTimeline,
    mobileNowDividerIndex,
    isViewingToday,
    handleJumpToToday,
    handleSelectDay,
    handleShowMonthAgenda,
    handlePreviousMonth,
    handleNextMonth,
  };
}

/**
 * The shape the two calendar modules receive. Passing the hook's return value
 * whole keeps them honest about being one subsystem, and is a good deal less
 * noise than threading thirty-odd props through the dashboard.
 */
export type CalendarDashboard = ReturnType<typeof useCalendarDashboard>;
