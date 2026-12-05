import { Settings } from "@/types";
import { SelectBase } from "@/components/ui/nativeBases";
import { DEFAULT_LIVE_TITLE_DELAY_MINUTES } from "@/lib/recordingPresentation";
import SettingsCard from "./SettingsCard";
import SettingsRow from "./SettingsRow";
import { SETTINGS_SELECT_CLASS } from "./settingsControls";

interface LiveMeetingSectionProps {
  settings: Settings;
  /** Apply and save immediately (a select is a discrete control). */
  onPersist: (newSettings: Settings) => void;
}

const DELAY_CHOICES = [0, 1, 2, 5, 10, 15, 30, 60, 120];

/**
 * What the AI does while a meeting records (per user), beside Speaker names
 * and Meeting Edge. Apart from the Meeting Edge card, because it runs whether
 * Meeting Edge is on or off.
 */
export default function LiveMeetingSection({ settings, onPersist }: LiveMeetingSectionProps) {
  const titleDelay = settings.live_title_delay_minutes ?? DEFAULT_LIVE_TITLE_DELAY_MINUTES;
  // A delay saved through the API that is not offered here still shows.
  const titleDelays = [...new Set([...DELAY_CHOICES, titleDelay])].sort((a, b) => a - b);

  return (
    <SettingsCard
      id="notes-during-meeting"
      title="During the meeting"
      description="What the AI does while a meeting records, whether Meeting Edge is on or off."
    >
      <SettingsRow
        id="notes-live-title-delay"
        label="Live title and summary"
        controlId="notes-live-title-delay-select"
        description="After this many minutes of a live meeting, give it a title and a summary of the transcript so far, from one call to your AI provider. Both are regenerated when the meeting ends, and a name you chose is kept."
      >
        <SelectBase
          data-ui-fill="control"
          data-ui-disabled-fill="control-disabled"
          data-ui-border="full"
          id="notes-live-title-delay-select"
          aria-describedby="notes-live-title-delay-select-help"
          value={titleDelay}
          className={SETTINGS_SELECT_CLASS}
          onChange={(event) =>
            onPersist({ ...settings, live_title_delay_minutes: Number(event.target.value) })
          }
        >
          {titleDelays.map((minutes) => (
            <option key={minutes} value={minutes}>
              {minutes === 0 ? "Off" : `After ${minutes} ${minutes === 1 ? "minute" : "minutes"}`}
            </option>
          ))}
        </SelectBase>
      </SettingsRow>
    </SettingsCard>
  );
}
