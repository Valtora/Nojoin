import { getTranscriptUtterances } from "@/lib/api";
import type { Recording, RecordingId, RecordingSpeaker, TranscriptUtteranceList } from "@/types";

const byId = (speakers: RecordingSpeaker[] | undefined) =>
  JSON.stringify([...(speakers ?? [])].sort((a, b) => a.id - b.id));

/**
 * Whether `reply` is no older than `recording`: it holds every line change the
 * recording's change counter covers, and the same speakers.
 */
const isAsNewAs = (reply: TranscriptUtteranceList, recording: Recording): boolean => {
  const linesRevision = recording.transcript?.lines_revision;
  return !!linesRevision && reply.revision >= linesRevision &&
    byId(reply.speakers) === byId(recording.speakers);
};

/**
 * The transcript read a page sends beside its first read of the recording,
 * rather than after it. The two can answer out of step, and the page takes the
 * recording's change counter as seen, so a reply that may be the older of the
 * two is not used: the caller reads the transcript again.
 */
export function createFirstTranscriptRead() {
  let started: {
    recordingId: RecordingId;
    controller: AbortController;
    reply: Promise<TranscriptUtteranceList | null>;
  } | null = null;

  const drop = () => {
    started?.controller.abort();
    started = null;
  };

  return {
    start(recordingId: RecordingId) {
      drop();
      const controller = new AbortController();
      started = {
        recordingId,
        controller,
        // The read that follows a failed one reports the failure.
        reply: getTranscriptUtterances(recordingId, undefined, controller.signal).catch(() => null),
      };
    },
    /** Ends a read nothing will use, such as a live recording's. */
    drop,
    /** The reply for `recording`, once; null when there is none to use. */
    take(recording: Recording): Promise<TranscriptUtteranceList | null> | null {
      if (started?.recordingId !== recording.id) return null;
      const { reply } = started;
      started = null;
      return reply.then((answer) => (answer && isAsNewAs(answer, recording) ? answer : null));
    },
  };
}

export type FirstTranscriptRead = ReturnType<typeof createFirstTranscriptRead>;
