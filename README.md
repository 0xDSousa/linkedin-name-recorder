<p align="center">
  <img src="assets/banner.svg" alt="LinkedIn Name Recorder — Event-driven PipeWire + mpv + Android Emulator audio pipeline on Linux" width="100%" />
</p>

Automate recording a LinkedIn name pronunciation clip on Linux (PipeWire) using an Android Studio Emulator and **any local audio file or YouTube URL**.

> [!NOTE]
> **Why does this exist?** Mostly to make LinkedIn a little more fun — and as an excuse to over-engineer a 10-second button press into a fun systems-integration exercise combining PipeWire virtual audio routing, anonymous `socketpair` IPC with `mpv`, QEMU audio stream introspection, `yt-dlp`, and Android emulator UI automation via `uiautomator2`.
>
> **For learning and educational purposes only.** This project is not affiliated with, endorsed by, or connected to LinkedIn. Please respect LinkedIn's Terms of Service and copyright when choosing audio clips.

Instead of relying on fragile hardcoded sleeps, `record_linkedin.py` is **fully event-driven**: it detects the exact moment Android opens the emulator microphone, unpauses a pre-loaded `mpv` instance in ~3–5 ms, stops as soon as playback drains (or LinkedIn hits its 10-second cap), restores your real microphone immediately, and pauses on LinkedIn's **Preview** screen so you can listen and click **Apply → Save** yourself.

Quick links: [Setup](#full-setup-guide-ubuntu-2404--pipewire) · [Usage](#usage) · [CLI Options](#cli-options) · [How It Works](#how-it-works) · [License](#license)

```mermaid
flowchart LR
    A["Audio File / YouTube URL"] --> B["yt-dlp<br/>10 s slice"]
    B --> C["mpv<br/>socketpair IPC"]
    C --> D["PipeWire<br/>pw-loopback virtual mic"]
    D --> E["QEMU / Android<br/>LinkedIn Recorder"]
```

## Full Setup Guide (Ubuntu 24.04 / PipeWire)

### 1. Install system dependencies
Make sure your system runs PipeWire (default on Ubuntu 24.04) and install the required audio/CLI tools:

```bash
sudo apt update && sudo apt install -y mpv pulseaudio-utils pipewire-bin ffmpeg
```

- `mpv` — audio playback into PipeWire
- `pulseaudio-utils` — provides `pactl` (PipeWire's PulseAudio compatibility CLI)
- `pipewire-bin` — provides `pw-loopback` (creates the temporary virtual microphone)
- `ffmpeg` — enables downloading only the requested ~10 s audio slice for YouTube URLs
- **Optional (recommended for YouTube URLs):** install `node` or `deno` so `yt-dlp` has a JavaScript runtime for full format extraction.

Install **[uv](https://docs.astral.sh/uv/)** if you don't already have it:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

### 2. Install Android Studio & create an emulator (AVD)
1. **Enable KVM hardware acceleration (Ubuntu/Linux):** the Android Emulator requires `/dev/kvm` access. If your user isn't in the `kvm` group yet:
   ```bash
   sudo apt install -y qemu-kvm
   sudo usermod -aG kvm "$USER"
   # Log out and back in for the new group membership to take effect
   ```
2. Install [Android Studio](https://developer.android.com/studio) (or Android SDK command-line tools) so that `~/Android/Sdk/platform-tools/adb` and `~/Android/Sdk/emulator/emulator` exist (or add them to your `PATH`).
3. Open **Android Studio → More Actions → Virtual Device Manager → Create Virtual Device**.
4. Pick a phone profile that includes the **Google Play Store** icon (e.g., Pixel 9 Pro XL) and download a matching **Google Play** system image.
5. Launch the emulator once and verify host microphone pass-through is enabled:
   - Open the emulator's **Extended Controls (`...`) → Microphone**.
   - Enable **"Virtual microphone uses host audio input"**.
   - *(Alternatively, verify `hw.audioInput=yes` in `~/.android/avd/<Your_AVD>.avd/config.ini`.)*
6. *(Optional sanity check)* Confirm ADB sees the running emulator:
   ```bash
   ~/Android/Sdk/platform-tools/adb devices
   # Should list something like: emulator-5554   device
   ```

### 3. Authenticate to LinkedIn inside the emulator
> **Credentials stay local:** `record_linkedin.py` never handles, prompts for, or stores any LinkedIn credentials, cookies, or tokens. You authenticate manually once inside your local Android Emulator.

1. Open the **Google Play Store** inside the emulator, sign in with a Google account, and install the **LinkedIn** app.
2. Launch **LinkedIn** and sign in to your account (complete any 2FA / email verification / CAPTCHA prompts directly in the emulator).
3. Grant **Microphone** permission to LinkedIn once:
   - Either via **Android Settings → Apps → LinkedIn → Permissions → Microphone → Allow only while using the app**,
   - Or by opening your **Profile → Edit intro → Name pronunciation**, holding the mic button once, and accepting Android's permission prompt.
4. Close the emulator cleanly so it saves a **Quick Boot snapshot** — future runs will boot straight back into your already-authenticated LinkedIn session in a few seconds.

### 4. Clone this repository and install Python dependencies
```bash
git clone https://github.com/0xDSousa/linkedin-name-recorder.git
cd linkedin-name-recorder
uv sync
```

This installs `uiautomator2` and `yt-dlp[default]` into an isolated `.venv`.

## Usage

### Record from any local audio file
Supports any format `mpv`/FFmpeg can play (`.mp3`, `.wav`, `.m4a`, `.ogg`, `.flac`, etc.):

```bash
uv run record_linkedin.py /path/to/your-clip.mp3 --close-after-save
```

### Record 10 seconds from a YouTube URL
Pass any YouTube (or `yt-dlp`-supported) URL directly. Only the requested ~10 s audio slice is downloaded to a temporary directory and deleted automatically when the run finishes:

```bash
# First 10 seconds of a video
uv run record_linkedin.py "https://www.youtube.com/watch?v=dQw4w9WgXcQ" --close-after-save

# Automatically respects ?t= / &t= / &start= timestamps in the URL (0:43 -> 0:53)
uv run record_linkedin.py "https://youtu.be/dQw4w9WgXcQ?t=43" --close-after-save

# Explicit start timestamp (supports seconds, MM:SS, HH:MM:SS, or 1m23s) and custom length
uv run record_linkedin.py "https://www.youtube.com/watch?v=dQw4w9WgXcQ" \
  --clip-start 1:23 --clip-duration 6 --close-after-save
```

### Clip length behavior
Your audio file does **not** need to be 10 seconds long:

- **Shorter than 10 s**: records the exact length of the clip, then releases the hold-to-record button as soon as `mpv` finishes draining its PipeWire buffer.
- **Longer than 10 s**: records the **first 10 seconds**. The instant LinkedIn reaches its 10-second limit and stops capturing, QEMU corks its PipeWire stream (`Corked: yes`), which the script detects immediately — stopping `mpv`, releasing touch, restoring your mic, and stopping on the Preview screen without waiting for the rest of the file.
- **Slice from the middle of a track**: combine `--clip-start` (e.g. `43`, `1:23`, `1m23s`) and optionally `--clip-duration` (e.g. `6`).

## CLI Options

| Option | Default | Description |
| --- | --- | --- |
| `audio_clip` | *(required)* | Local audio file path **or** YouTube / `yt-dlp`-supported URL. |
| `--clip-start` | `None` | Start timestamp (`43`, `43.5`, `1:23`, `1m23s`). For YouTube URLs with `?t=` / `&t=`, that timestamp is used automatically unless overridden. |
| `--clip-duration` | `None` | Duration in seconds to play/download (LinkedIn caps recordings at 10 s; defaults to full file for local files, or a 10.5 s slice for URLs). |
| `--volume` | `100` | Playback volume percentage passed to `mpv`. |
| `--close-after-save` | `False` | After restoring host audio, wait until you tap **Apply → Save** in LinkedIn (returning to your profile screen), then shut down the emulator cleanly (`adb emu kill`). |
| `--avd` | auto | AVD name to launch when no emulator is running (auto-selected if only one AVD exists). |
| `--no-launch` | `False` | Do not auto-launch the Android Emulator if no device is connected. |
| `--no-navigate` | `False` | Require LinkedIn to already be open on the **Hold to record** screen. |
| `--start-delay` | `0.0` | Optional extra delay (seconds) after the mic-uncork event before unpausing `mpv`. |
| `--end-buffer` | `0.0` | Optional extra hold (seconds) after PipeWire drains `mpv`. |
| `--serial` | `None` | Specific ADB device serial (when multiple devices/emulators are attached). |

## How It Works

1. **Audio preparation**: If given a URL, downloads just the target audio slice via `yt-dlp` into a temporary directory (deleted in `finally`).
2. **Emulator & UI navigation**:
   - Launches the AVD if no device is connected and waits for `adb wait-for-device` + `sys.boot_completed`.
   - Walks LinkedIn automatically to the **Hold to record** button (`com.linkedin.android:id/voice_recorder_voice_button`) from the Android Home screen, LinkedIn feed, profile drawer, profile page, **Edit intro**, or **Preview** (**Retake → Replace**).
   - **Safety**: Never clicks **Delete**, **Apply**, or **Save**.
3. **Event-driven PipeWire virtual mic**:
   - Subscribes to `pactl subscribe` (unbuffered `select()` reader) before launching `pw-loopback` (`virtual_mic_in` sink → `virtual_mic_out` source).
   - Switches the default input source to `virtual_mic_out` and confirms QEMU's capture stream (`qemu-system-*`) is bound to it.
4. **Zero-latency `mpv` playback trigger**:
   - Starts `mpv` paused over an anonymous `socketpair` IPC channel (`--input-ipc-client=fd://<fd>`) and waits for `{"event": "file-loaded"}`.
   - Presses `d.touch.down(x, y)` on the record button and waits for QEMU's PipeWire stream to uncork (`Corked: no`, falling back to `adb logcat` `MediaCodecSource (audio) started` on non-QEMU devices), then unpauses `mpv` immediately.
5. **Clean completion & restoration**:
   - Concurrently watches for `mpv` to finish draining into `virtual_mic_in` **or** for LinkedIn to stop capture at the 10 s cap (`Corked: yes`), then releases touch and confirms the **Preview** screen.
   - Always releases touch, stops `mpv`, restores your original default PipeWire input source (and moves QEMU's capture stream back), terminates `pw-loopback`, and deletes temporary files in `finally`.
   - With `--close-after-save`, waits for LinkedIn to return to your profile screen after you tap **Apply → Save**, then cleanly shuts down the emulator (`adb emu kill` + `adb wait-for-disconnect`).

## License

This project is licensed under the **MIT License** — see [LICENSE](LICENSE) for details.
