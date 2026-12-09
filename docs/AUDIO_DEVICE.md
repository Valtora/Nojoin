# Audio Device Setup

**Microphone and an audio device** records a meeting's sound in any desktop browser, Firefox and Safari included, with no share picker. The meeting app plays into a virtual audio device, Nojoin records that device beside your microphone, and you keep hearing the meeting in your headset. The meeting and your voice stay on separate channels.

You set it up once on each computer. This guide covers the setup on Windows, macOS and Linux, then the settings in Nojoin and a test recording. [CAPTURE.md](CAPTURE.md#recording-an-audio-device) describes how Nojoin records the device, and what happens when it disappears in the middle of a meeting.

## Before You Start

- **Wear headphones or a headset.** Through speakers, your microphone hears the meeting as well, and the recording gets it twice, the second copy a moment late.
- **Avoid a Bluetooth headset's microphone.** While its microphone is open, a Bluetooth headset switches to a hands-free mode with low-quality sound, both in your ears and in what it records of you. Use a wired headset, or keep the Bluetooth headset for listening and use another microphone in the meeting app and in Nojoin.

Each meeting app chooses where its own sound plays, and the setup below changes that setting:

| App | Speaker setting |
| --- | --- |
| Microsoft Teams | **Settings > Devices**, **Speaker** |
| Zoom | **Settings > Audio**, **Speaker** |
| Google Meet | **More options > Settings > Audio**, **Speakers** |

Nojoin records everything that plays into the device. Send only the meeting app there and only the meeting is recorded. Send the whole computer's sound there and notifications, videos and anything else playing are recorded too.

## Windows: VB-CABLE

VB-CABLE is a virtual cable from VB-Audio, free to use, with donations welcome. Sound played into **CABLE Input** comes out of **CABLE Output**. The names read backwards: **CABLE Input** is a speaker the meeting app plays into, and **CABLE Output** is the microphone-like input Nojoin records.

### Install VB-CABLE

1. Download the VB-CABLE driver pack from [vb-audio.com/Cable](https://vb-audio.com/Cable/) and extract the whole zip file into a folder.
2. In that folder, right-click **VBCABLE_Setup_x64.exe** (**VBCABLE_Setup.exe** on 32-bit Windows), choose **Run as administrator**, and select **Install Driver**. Setup can show as not responding for a few seconds. Wait for the message that says it has finished.
3. Restart the computer.
4. Open **Settings > System > Sound**. Check that **Output** is still your headset and **Input** your microphone, and set them back if either now names CABLE.

### Send The Meeting To CABLE Input

Set the meeting app's speaker to **CABLE Input (VB-Audio Virtual Cable)**. Leave its microphone on your own microphone.

If the app has no speaker setting, set its output in Windows instead. For a meeting in a browser tab, the app is the browser. In Windows 11 that is **Settings > System > Sound > Volume mixer**: expand the app and set **Output device**. In Windows 10 it is **Settings > System > Sound > App volume and device preferences**.

Don't make CABLE Input the Windows default output under **Settings > System > Sound**. As the default it carries every sound the computer makes into the recording.

The meeting is now silent to you. The next step lets you hear it.

### Hear The Meeting

1. Press **Windows+R**, type `mmsys.cpl` and press Enter. The **Sound** window opens. In Windows 11, **Settings > System > Sound > More sound settings** opens it too.
2. On the **Recording** tab, select **CABLE Output** and choose **Properties**.
3. On the **Listen** tab, tick **Listen to this device**, set **Playback through this device** to your headset by name, and choose **OK**.

Pick the headset by name rather than **Default Playback Device**. If the default output ever became CABLE Input, the cable would play into itself.

Listen stays on, so the meeting app can stay on CABLE Input for every call, recorded or not. Without it you hear nothing from the meeting, though Nojoin still records it.

### Check The Cable

Play something through the meeting app, or through the app you set to CABLE Input, and watch the **Recording** tab of the **Sound** window. The level meter beside **CABLE Output** moves while it plays. If it stays still, nothing is reaching the cable and Nojoin will record silence on that side, even though you can hear the sound: check the app's output device again.

### Stereo Mix Instead

Some sound cards have a **Stereo Mix** input, which records everything that sound card plays, from every app, with nothing to install. If the **Recording** tab of the **Sound** window doesn't show it, right-click the list, choose **Show Disabled Devices**, then right-click **Stereo Mix** and choose **Enable**. Choose **Stereo Mix** as Nojoin's **Audio device**.

Stereo Mix hears nothing played through a USB or Bluetooth headset, because that sound never reaches the sound card.

## macOS: BlackHole

BlackHole is a virtual audio device from Existential Audio. Sound played into **BlackHole 2ch** can be recorded from **BlackHole 2ch**. A Multi-Output Device plays the meeting into BlackHole and into your headphones at the same time, so you hear the meeting while Nojoin records it.

### Install BlackHole 2ch

1. Quit the apps that play or record sound, the meeting app and the browser included.
2. Install **BlackHole 2ch** from Existential Audio's site, [existential.audio/blackhole](https://existential.audio/blackhole/), or with Homebrew: `brew install blackhole-2ch`.
3. Restart the Mac if the installer asks.

### Create A Multi-Output Device

1. Open **Audio MIDI Setup**, in **Applications > Utilities**.
2. If the **Audio Devices** window is not open, choose **Window > Show Audio Devices**.
3. Select **+** at the bottom left of the window and choose **Create Multi-Output Device**.
4. With the new device selected, tick **Use** for your headphones first, then for **BlackHole 2ch**.
5. Set **Primary Device** to your headphones.
6. Tick **Drift Correction** for **BlackHole 2ch**.

To tell it apart later, click its name in the list and type a new one, such as **Meeting output**.

BlackHole's own guide says AirPods should not be the **Primary Device**. With AirPods, tick **Use** for the Mac's built-in output as well, make it the **Primary Device**, and mute it.

### Send The Meeting To The Multi-Output Device

Set the meeting app's speaker to the Multi-Output Device. Leave its microphone on your own microphone, never **BlackHole 2ch**.

If the app has no speaker setting, choose the Multi-Output Device as the Mac's output in **System Settings > Sound**, under **Output**. Everything the Mac plays is then recorded, so switch back to your headphones after the meeting.

macOS cannot change the volume of a Multi-Output Device, so the volume keys do nothing while it plays the meeting. Change the volume in the meeting app, or select your headphones in Audio MIDI Setup and set theirs there.

In Nojoin, the **Audio device** is **BlackHole 2ch**. The Multi-Output Device is an output and never appears in the list.

## Linux: PipeWire Or PulseAudio

PipeWire and PulseAudio give every output a monitor, an input that carries what the output plays. Each is named **Monitor of** and the output's name, such as **Monitor of Built-in Audio Analog Stereo**. Nothing needs installing or rerouting, and you hear the meeting through your headset as before.

1. Find the output the meeting plays through, in your desktop's sound settings or the meeting app's speaker setting.
2. In Nojoin, choose **Monitor of** that output as the **Audio device** ([Set Up Nojoin](#set-up-nojoin)).

The monitor carries everything the output plays, so silence notifications during a meeting you record.

`pactl list short sources | grep monitor` lists the monitors in a terminal, one for each output. In **pavucontrol** (PulseAudio Volume Control, which works with PipeWire too), the **Input Devices** tab lists them with **Show** set to **Monitors**.

### When The Browser Lists No Monitor

Chrome, Edge and other Chromium browsers on Linux leave monitors out of their inputs and refuse to record one. Firefox lists them. Where no **Monitor of** input appears, create a virtual input that copies the monitor. Browsers list it like a microphone.

1. Create the input from the monitor of your default output:

   ```bash
   pactl load-module module-remap-source master="$(pactl get-default-sink).monitor" source_name=meeting_audio source_properties=device.description=Meeting-audio
   ```

   If the meeting plays through another output, find its name with `pactl list short sinks` and put that name in place of `$(pactl get-default-sink)`.

2. In Nojoin, select **Refresh devices** and choose **Meeting-audio** as the **Audio device**.

The command works on PulseAudio and on PipeWire's PulseAudio service, `pipewire-pulse`. It prints a number. `pactl unload-module` with that number removes the input. The input lasts until the sound server restarts, as it does when the computer restarts, so run the command again after a restart.

On PipeWire, `pw-loopback` creates the same input for as long as the command runs, and Ctrl+C removes it:

```bash
pw-loopback -C "$(pactl get-default-sink)" --capture-props='stream.capture.sink=true' --playback-props='media.class=Audio/Source node.name=meeting_audio node.description=Meeting-audio'
```

Keep **Meeting-audio** out of your default input and the meeting app's microphone. As either, it would send the meeting back into the call.

## Set Up Nojoin

1. Open **Settings > Recording**.
2. Select **Refresh devices** and allow the microphone when the browser asks. Until then the browser keeps the names of its inputs to itself, so **Microphone** offers only **System default** and **Audio device** only **None**. In Firefox, tick **Remember this decision** in its prompt.
3. Set **Recording source** to **Microphone and an audio device**.
4. Set **Microphone** to your microphone by its name, not **System default**. If the computer's default input ever became the virtual device, **System default** would record the meeting in place of your voice.
5. Set **Audio device** to the device from your system's section: **CABLE Output** or **Stereo Mix** on Windows, **BlackHole 2ch** on a Mac, and **Monitor of** your output or **Meeting-audio** on Linux.
6. To check your microphone's level, select **Start input test** and speak, then **Stop input test**. The test covers the microphone only. The test recording below checks the audio device.

The settings belong to this browser. Another browser, or another computer, needs them chosen again.

## Make A Test Recording

Record a minute or two before relying on the setup in a real meeting.

1. Have the meeting app play something: its speaker test, a test call (Teams has **Make a test call** under **Settings > Devices**), or a call with a colleague.
2. Select **Start Meeting**. No share picker opens. Allow the microphone if the browser asks.
3. Talk while the meeting app plays. The live waveform moves for both, and the **Transcript** tab shows your words and the meeting's a few seconds behind.
4. Select **Stop** and wait for processing to finish.
5. Play the recording back. You should hear your voice and the meeting, each once.

If either is missing or doubled, see [Troubleshooting](#troubleshooting).

## Browser Notes

- **Chrome, Edge and other Chromium browsers** can also record a meeting tab or the whole screen's sound with **Microphone and system audio**, which needs none of this setup ([CAPTURE.md](CAPTURE.md#choosing-tab-window-or-entire-screen)). On Linux they list no monitors, so use the virtual input from [When The Browser Lists No Monitor](#when-the-browser-lists-no-monitor).
- **Firefox** names its inputs only after Nojoin has opened the microphone on that visit. On a later visit Settings shows your chosen microphone and device under the names they had when you chose them, so select **Refresh devices** only to change one. With **Remember this decision** ticked it lists them without asking. A device you have chosen stays chosen, and is recorded, without being listed again. Private windows forget the choice.
- **Safari** names its inputs only once the microphone is allowed for the site, so select **Refresh devices** there too.

## Troubleshooting

### You hear nothing from the meeting

- **Windows.** Turn on **Listen to this device** for **CABLE Output**, playing through your headset ([Hear The Meeting](#hear-the-meeting)).
- **Mac.** Set the meeting app's speaker to the Multi-Output Device, not **BlackHole 2ch**, and check that **Use** is ticked for your headphones in that device.
- **Linux.** A monitor changes nothing you hear. Check the output's own volume, and that the meeting app plays through it.

### You hear yourself, or there is an echo

- **You hear your own voice.** On Windows, **Listen to this device** is on for your microphone. Turn it off there, and on for **CABLE Output** only.
- **Other people hear themselves.** The meeting app's microphone is the virtual device (**CABLE Output**, **BlackHole 2ch**, a monitor or **Meeting-audio**), so it sends the meeting back into the call. Set the app's microphone to your own, and check that the computer's default input is your microphone too.
- **The recording has the meeting twice, one copy a moment late.** Your microphone hears the meeting through speakers. Wear headphones.
- **A loud repeating echo on Windows.** **Playback through this device** on the **Listen** tab is **CABLE Input**, or **Default Playback Device** while CABLE Input is the default output, so the cable plays into itself. Choose your headset by name.

### Nojoin says the microphone and the audio device are the same input

Recording one input on both channels would lose your voice, so Nojoin refuses to start.

- **The audio device and the microphone are the same input.** **Microphone** and **Audio device** name the same input in **Settings > Recording**. Set **Microphone** to your microphone.
- **The microphone opened the same input as the audio device.** **Microphone** is at **System default**, and the computer's default input is the virtual device. Choose your microphone by name in **Settings > Recording**, and set the computer's default input back to your microphone. On Windows it is under **Settings > System > Sound**, **Input**. On a Mac it is **System Settings > Sound**, **Input**. On Linux, use your desktop's sound settings.

### The device is not in the list

- Select **Refresh devices** and allow the microphone. If the page says the microphone was not allowed, allow it for the site from the browser's address bar, then select **Refresh devices** again.
- Restart the browser if it was open while you installed VB-CABLE or BlackHole. VB-CABLE also needs the computer restarted once it is installed.
- **Windows.** An input turned off in the **Sound** window is not listed. On its **Recording** tab, right-click the list, choose **Show Disabled Devices**, then right-click the device and choose **Enable**.
- **Mac.** The browser needs to be allowed in **System Settings > Privacy & Security > Microphone**.
- **Linux.** Chromium browsers list no monitors ([When The Browser Lists No Monitor](#when-the-browser-lists-no-monitor)). A monitor goes when its output does, so check that the headset is connected. **Meeting-audio** is gone after a restart until you run the command again.
- A choice made in another browser does not carry over.

### One side is silent in the recording

- **The meeting is silent and your voice is there.** The meeting app plays somewhere other than the device. Check its speaker setting ([Before You Start](#before-you-start)). On Windows, the **Recording** tab of the **Sound** window shows a level meter beside **CABLE Output** that moves while the meeting plays. On a Mac, check that **Use** is ticked for **BlackHole 2ch** in the Multi-Output Device. On Linux, check that you chose the monitor of the output the meeting plays through. During a recording, **pavucontrol**'s **Recording** tab shows which input each of the browser's recording streams reads from.
- **The meeting is in the recording, but only faintly on your microphone's side.** A headset microphone can pick up the meeting from your headphones, and Nojoin raises quiet input, so the meeting can be transcribed from the microphone while the device records nothing. Treat it as the case above: the meeting is not reaching the device.
- **The meeting is there but faint.** Raise **Shared-audio gain** in **Settings > Recording**.
- **Your voice is silent and the meeting is there.** Check that **Microphone** in **Settings > Recording** names your microphone and that it isn't muted on the headset or by the system, then check its level with **Start input test**.

## Related Docs

- [CAPTURE.md](CAPTURE.md)
- [USAGE.md](USAGE.md)
- [GETTING_STARTED.md](GETTING_STARTED.md)
