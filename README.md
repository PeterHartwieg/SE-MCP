# SE-MCP

Lets an AI assistant see and control your Space Engineers 1 ships, stations and suit, through the [Model Context Protocol](https://modelcontextprotocol.io) (MCP). Ask it what's in your cargo, to dock the fighter, to box every incoming meteor on your HUD, or to write a programmable block script, and it does it in your running game.

```
AI client ──MCP/stdio──▶ server/ (Python) ──TCP 127.0.0.1:8765──▶ SEMcp plugin (inside the game, via Pulsar)
```

Status: in active development (milestone M7 of [PLAN.md](PLAN.md)). Single player and your own client only; there are no prebuilt releases yet, so you build it from source.

## What it can do

The AI gets about 100 tools that work on your live game. You talk to it normally ("why won't my ship fly?", "make 50 steel plates") and it picks the tools. You can refer to ships and blocks by name ("the Red Ship", "the cargo"), and leaving the ship out means the one you're in or standing next to. Each group below lists example requests and the tools behind them.

### Look around

It can read anything you could see in the game's terminal, plus what's around you.
- *"What am I looking at?"*, *"What's wrong with this ship?"*, *"How long will my hydrogen last?"*
- **You and your suit:** what you're controlling and aiming at, health, energy, oxygen, hydrogen, helmet and jetpack, and the gravity, atmosphere, weather and time of day where you are. `se_status`, `looked_at`, `suit_status`, `environment`
- **Ships and stations:**
  - Nearby grids and a one-call status: power, fuel, cargo, speed and damage.
  - A HUD-style check that warns about anything that would stop the ship flying, like thrusters off, recharge-only batteries or overrides still on.
  - How long batteries, uranium, gas and your suit will last at the current rate.
  - `list_grids`, `ship_status`, `ship_hud`, `forecast`, `damage_report`
- **Blocks:** list a ship's blocks, groups and toolbars, or open one block's full terminal page: settings, actions, inventory and CustomData. `list_blocks`, `inspect_block`, `list_groups`, `toolbar`
- **Pictures:**
  - A screenshot of your screen.
  - The view through any camera block, rendered in the background so your own view isn't touched.
  - A "drone shot" of a whole ship from any side.
  - `screenshot`, `list_cameras`, `camera_view`, `ship_photo`

### Change things on your ships

Anything you'd do in the terminal, without opening it.
- *"Turn off all the lights"*, *"Rename the thrusters by direction"*, *"Set the antenna to 5 km"*
- **Blocks:** turn them on or off, run terminal actions, set properties (thrust override, rotor speed, colours...), rename one or many, and edit CustomData. `block_action`, `group_action`, `toggle_blocks`, `set_block_property`, `rename_block`, `rename_blocks`, `set_custom_data`
- **Groups and toolbars:** create and edit block groups, and fill toolbar slots on cockpits, button panels, timers and your own toolbar. `edit_group`, `set_toolbar_slot`
- **Screens:** write text on LCDs and cockpit screens, or switch them to built-in apps like the artificial horizon or the hydrogen gauge. `list_screens`, `write_screen`, `set_screen_mode`
- **Messages and GPS:** pop up a HUD notification or chat line for you, and manage your GPS points. `say`, `list_gps`, `add_gps`, `remove_gps`
- **Your suit:** helmet, jetpack, dampeners and lights, as if you pressed J/X/Z/L. `suit_controls`
- **Safety:** save the world as a restore point before something risky. `save_world`

### Inventory and production

- *"Where's my uranium?"*, *"Put all the ore in the ore containers"*, *"Queue enough parts for 10 gyroscopes"*
- **Items:** find items across a ship, and move them between containers or to and from your suit, through the conveyors like a drag in the terminal. `inventory`, `find_items`, `move_items`
- **Tidying:** tag containers `[Ore]`, `[Ingots]`, `[Components]` and so on, and it proposes a plan to sort everything. It only moves anything after you say yes. `organize_inventory`
- **Production:** see what assemblers and refineries are doing, look up recipes using this world's costs, queue or remove jobs, and work out what a block costs right down to ore, compared with what the ship holds. `production`, `recipe`, `queue_production`, `remove_from_queue`, `clear_production_queue`, `block_cost`
- **Building:** read your build planner (the G menu) and pull its components into your suit; check a projector's progress and queue what's missing. `build_planner`, `projector_status`

### Programmable blocks

- *"Write a script that shows cargo fill on the bridge LCD"*
- Read a programmable block's code and output, write a new script and compile it (with the compiler's errors reported back), run it with an argument, and recompile a crashed one. The old code is backed up before every write. `read_pb_code`, `write_pb_script`, `run_pb`, `pb_output`, `recompile_pb`

### Fly

- *"Fly to the Iron Asteroid GPS"*, *"Turn us around"*, *"Dock the fighter on the Red Ship"*, *"Land on the platform"*
- **Autopilot:** fly to a GPS point or coordinates using the ship's Remote Control, check progress, and stop. `fly_to`, `autopilot_status`, `stop_autopilot`
- **Turning:** rotate by angles, point a side or the fixed guns at a ship or GPS point, or face the solar panels at the sun. `rotate_ship`, `point_ship`, `align_to_sun`
- **Docking:** fly a ship's connector onto another ship's or station's connector and lock it, even starting from parked on landing gear. Undock and back off. `docking_status`, `dock`, `undock`
- **Landing:** measure the surface of a ship or station, find a flat spot the whole ship fits on, land on landing gear and magnetic plates, and lock. `surface_map`, `land`, `landing_gear`

### Sensors, radio and ore

- *"Is anything out there?"*, *"What's that signal?"*, *"Where's the nearest ice?"*
- **Contacts:** one merged picture of what the ship knows about: radio signals, turret targets and sensor detections, with speeds. `contacts`
- **Radio:** hear antenna, beacon and laser antenna signals, including ones relayed through your own antennas. Manage your antennas and beacons (radius, going quiet), and link laser antennas. `radio_signals`, `radio_equipment`, `set_radio`, `laser_link`
- **Sensors and scanning:** sensor blocks and what they detect; camera raycasts like a scanner script; and tracking a moving ship with the cameras, like a lidar script. `sensors`, `camera_scan`, `track_target`
- **Ore:** what your ore detectors show on the HUD, per ore and nearest first, with an optional GPS mark. `ore_scan`

### Combat

Firing is off until you set `"allowWeapons": true` in the settings (see Settings below).
- *"What are the turrets shooting at?"*, *"Target their reactor"*
- See every weapon, what it's targeting and its ammo. Change turret targeting, aim turrets (leading moving targets), aim at one block on another ship, fire, and switch magazines. `weapons`, `set_turrets`, `aim_turrets`, `target_block`, `fire_weapons`, `load_magazine`

### Draw on your HUD

Only you see these. They hide with the HUD and while a menu or terminal is open.
- *"Put my fuel on the HUD"*, *"Box any incoming meteors"*, *"Point me at the connector"*
- **Panels and drawings:** live ship status panels (hydrogen, battery, uranium, cargo, speed) whose bars go red when low. Text, boxes, bars, lines, arrows, circles and game icons, any of which can stay live with game data.
- **Pinned to the world:** brackets around a ship or block, and arrows pointing at it. Off screen, an arrow at the screen edge points the way.
- **Trackers:** keep a box with name, distance and time to impact around every meteor, missile, enemy, neutral, ship or player nearby.
- **Glow:** make blocks glow so you can find them, for example every damaged one.
- `hud_ship_panel`, `hud_draw`, `hud_track`, `hud_list`, `hud_remove`, `hud_clear`, `highlight_blocks`, `clear_highlights`

### Remember things

- **Ship notes:** a notes file per ship for the next agent: custom scripts (cruise control, auto-docking), odd layouts and your habits. The AI reads it before flying that ship. `ship_notes`, `write_ship_notes` (see [Ship notes](#ship-notes))
- **Watches:** "tell me when hydrogen is below 20%". A watch checks a value every few seconds and wakes the in-game AI when the condition is met. `watch`, `list_watches`, `remove_watch`, `recent_events`
- **Personality:** the in-game AI's name and manner, and what it has learned about you. `ai_soul`, `write_ai_soul`, `ai_soul_presets`, `use_ai_soul` (see [In-game companion](#in-game-companion))

### Limits and safety

- It works in **single player** (or as the host) on **your own game**. It only changes grids you own, share with your faction, or that nobody owns, within `maxRangeMeters`. Other players' ships can be looked at, but not controlled.
- **Off switches** in the settings: `readOnly` blocks every change; weapons need `allowWeapons`; autopilot, scripts and screenshots each have their own switch.
- **Asks before acting:** tools that would be costly to get wrong, such as organizing inventory, report the plan first. The in-game AI is told to ask before risky actions.
- **Not a cheat tool:** it doesn't spawn items or blocks, and everything it changes is something you could do yourself in the game. Some tools do know more than you could see. For example, `list_grids` and the HUD trackers find ships behind an asteroid. A "fair play" mode is planned that limits it to what your antennas, cameras and sensors could know ([PLAN.md](PLAN.md), M8).

## Install

You need Windows, Space Engineers 1 on Steam, and about 15 minutes.

### 1. Prerequisites

- [Pulsar](https://github.com/SpaceGT/Pulsar/releases/latest), the plugin loader, installed to its default `%AppData%\Pulsar` (the [installer](https://github.com/StarCpt/Pulsar-Installer) does this). Launch the game through it once to check it works.
- The [.NET SDK](https://dotnet.microsoft.com/download) 9 or newer, to build the plugin.
- [uv](https://docs.astral.sh/uv/getting-started/installation/), which runs the Python side and fetches Python 3.11+ if you don't have it. Make sure `uv` is on your PATH (`uv --version` in a new terminal).
- An MCP client, such as [Claude Code](https://claude.com/claude-code) or Claude Desktop.

### 2. Get the code and point it at your game

```bash
git clone <this repo's URL> SE-MCP
cd SE-MCP
```

If the game isn't in Steam's default library (`C:\Program Files (x86)\Steam\steamapps\common\SpaceEngineers`), copy `Directory.Build.local.props.example` to `Directory.Build.local.props` and set `SEBin` to your game's `Bin64` folder. That file is yours and isn't committed.

### 3. Build

```bash
dotnet build SEMcp.sln -c Release
```

This puts the plugin where Pulsar and the game look for it:

| File | Goes to |
|---|---|
| `SEMcp.Loader.dll` | `%AppData%\Pulsar\Legacy\Local` and `...\Interim\Local` |
| The rest of the plugin | `%AppData%\SpaceEngineers\SEMcp\host\` |

### 4. Enable it in Pulsar (one time)

1. Start the game through Pulsar. Steam launch option: `"%AppData%\Pulsar\Legacy.exe" %command%`. Use `Interim.exe` for the .NET 10 version; it has its own plugin list.
2. Main menu → **Plugins** → **+** → find **SEMcp.Loader** → enable → **Apply**. The game restarts.
3. Load a world. The newest `%AppData%\SpaceEngineers\SpaceEngineers_*.log` should show:

```
[SEMcp] Listening on 127.0.0.1:8765
[SEMcp] Host generation 1 started (...)
```

The first start writes `%AppData%\SpaceEngineers\SEMcp\config.json` with a random access token. Keep it private: anything with the token can control your game.

### 5. Connect your AI client

**Claude Code:** open it in this folder. The repo's [.mcp.json](.mcp.json) registers the `space-engineers` server (it needs `uv` on PATH). Approve it when asked.

**Other clients** (Claude Desktop's `claude_desktop_config.json` and similar): add

```json
{ "mcpServers": { "space-engineers": {
    "command": "uv",
    "args": ["--directory", "C:/path/to/SE-MCP/server", "run", "se-mcp"] } } }
```

Use the full path to `uv.exe` as `command` if it isn't on PATH.

Then, with a world loaded, ask "what am I looking at?". The AI should call `se_status` and tell you.

### Settings

`%AppData%\SpaceEngineers\SEMcp\config.json` (restart the game after editing):

| Key | Default | What it does |
|---|---|---|
| `readOnly` | `false` | Block every change; the AI can only look |
| `allowWeapons` | `false` | Allow firing weapons |
| `allowAutopilot` | `true` | Allow flying ships |
| `allowPbCodePush` | `true` | Allow writing programmable block scripts |
| `allowScreenshots` | `true` | Allow screenshots and camera renders |
| `maxRangeMeters` | `50000` | How far away the AI can see and act |
| `chatPrefix` | `"/ai"` | Chat lines starting with this go to the in-game AI; empty turns it off |
| `port`, `token` | `8765`, random | The local connection |

### Troubleshooting

- **No `[SEMcp]` lines in the log:** the plugin isn't enabled in Pulsar for the flavour you launched (Legacy and Interim have separate lists).
- **Build says "Space Engineers not found":** set `SEBin` (step 2).
- **The client can't start the server:** `uv` isn't on PATH for the client; use the full path to `uv.exe`.
- **Screenshots come back blank:** a known quirk of the window capture; `screenshot` with `hide_hud=true` renders the view in-engine instead.

## In-game companion

Talk to the AI from inside the game without alt-tabbing. Only you see the conversation:
- **Chat:** type `/ai <message>`, e.g. `/ai how much ice do we have?`. `/ai reset` starts a fresh conversation.
- **Comms tab:** open the terminal's Comms tab and pick **-Suit AI-**. Type normally; replies stay in that conversation.

It also speaks up on its own when a **watch** fires ("your oxygen is at 15%"). Replies come from "Suit AI" when you're on foot or "Ship AI" when you're seated, unless you give it a name.

### How it works

The plugin can't think on its own: it passes your messages to a small program on your PC, the **companion runner**. The runner keeps one [Claude Code](https://claude.com/claude-code) process open in the background and hands it each message. That process has this project's tools, so it can act in the game the same way an AI client can.

```
/ai message ──▶ plugin ──▶ se-mcp-runner ──▶ claude (headless) ──tools──▶ plugin ──▶ reply in chat / Comms
```

The runner must be running while you play; if it isn't, nobody answers. You don't need a separate AI client open for the in-game companion: the runner is the client.

### Set it up (one time)

1. **Finish the [Install](#install) steps** (the plugin must be loaded and `uv` on PATH).
2. **Install Claude Code**, Anthropic's command-line tool, with the [install instructions](https://docs.claude.com/en/docs/claude-code/setup). Check that `claude --version` works in a new terminal.
3. **Log in:** run `claude` once and follow the login (or `claude auth login`). The companion uses whatever Claude Code is logged in with: your Claude subscription (Pro or Max) or an Anthropic API key. Usage counts against that plan or key like any other Claude Code use.

### Run it (each time you play)

Start the game and load a world. Then, in a terminal in the repo folder:

```bash
cd server
uv run se-mcp-runner
```

You'll see `SE-MCP companion: answering '/ai' chat, ...` and then `Connected to the game; listening.`. It's fine to start it before the game: it waits for the game and reconnects if you reload.

In game, one short line at the top of your HUD shows what the AI is doing: `Listening`, `Thinking` or `Answering` (and, with `--require-ai-core`, `COMMS LOST` when it can't be reached). Errors don't show there; the runner's terminal says what went wrong. The line disappears about a minute after the runner stops. Type `/ai hello` to check. Stop the runner with Ctrl+C.

Options:

| Option | Default | What it does |
|---|---|---|
| `--model <name>` | `opus` | Which Claude model answers, e.g. `--model haiku` for faster, cheaper replies or `--model sonnet` |
| `--effort <level>` | `medium` | Claude Code reasoning effort, passed as `--effort` to the `claude` CLI: `low`, `medium`, `high`, `xhigh`, or `max` |
| `--idle-reset-hours <hours>` | `0` | Hours of quiet before starting a fresh conversation. `0` keeps one session across play sessions and relies on Claude Code's auto-compaction. Pass `3` to restore the old 3-hour idle reset |
| `--radio` | off | Ask for 1-2 spoken radio-style sentences and flatten markdown or lists in replies, ready for voice playback |
| `--timeout <seconds>` | `600` | How long one answer may take before it gives up |
| `--claude <path>` | `claude` on PATH | Path to the Claude Code program if it isn't on PATH. On Windows, npm's `claude.cmd` is resolved to the `claude.exe` it runs (`<npm>\node_modules\@anthropic-ai\claude-code\bin\claude.exe`) and that is started directly, never through `cmd.exe` (which cuts the arguments at the first newline) |
| `--voice` | off | Push-to-talk voice calls into the same conversation (see [Voice calls](#voice-calls)) |
| `--require-ai-core` | off | Only answer while you have a link to a powered `[AI-CORE]` block (see [The AI core](#the-ai-core)) |
| `--worker-model <name>` | `opus` | Model for background workers (see [Background workers](#background-workers)) |
| `--worker-effort <level>` | `medium` | Reasoning effort for workers, passed as `--effort` to their `claude` processes |
| `--no-workers` | off | No background workers: the companion does every job in its own turn |

### Voice calls

With `--voice` you talk to the AI over a push-to-talk radio. Hold the key, speak, let go: OpenAI transcribes the clip, the transcript goes into the **same** conversation as `/ai` chat (same session, same game tools), and the reply is spoken back by a crisp, dryly witty ship's AI (OpenAI's `onyx` voice) through a clean synthetic comms effect. Voice replies stay on the radio: they aren't posted in the chat box unless you pass `--voice-echo-chat`. Typed `/ai` chat and the Comms tab still answer in writing. `--voice` turns on `--radio` replies; the model, effort and session settings stay as above.

To get the reply going sooner, silence at the start and end of your clip is trimmed before it's uploaded for transcription (a hold with nothing said is ignored like a tap). Voice turns tell the AI to answer greetings and banter in one short sentence without calling game tools. OpenAI speech is streamed: playback starts on the first chunk of audio while the rest is still being generated. ElevenLabs replies play once the whole clip has arrived.

1. **Get an OpenAI API key** at [platform.openai.com](https://platform.openai.com/api-keys) and set it in the terminal you start the runner from. Keep it out of files in this repo.
   ```powershell
   $env:OPENAI_API_KEY = "sk-..."   # PowerShell; use setx OPENAI_API_KEY ... to keep it
   ```
2. **Pick your audio devices:** `uv run se-mcp-runner --list-audio-devices` prints every input and output with a number. Pass the number or part of the name.
3. **Start it:**
   ```bash
   uv run se-mcp-runner --voice --mic-device "Arctis Nova" --output-device "Sonar - Aux"
   ```

In game, hold **V** (or your `--ptt` key) and speak. The same HUD line says `Listening` while the key is down, `Thinking` while your words are transcribed and the AI works, and `Answering` for the whole spoken reply, then `Listening` again. If a voice turn fails (transcription, Claude or speech), it goes back to `Listening` and the runner's terminal says why (with `--voice-echo-chat`, the in-game chat gets a short notice too).

If the key-up is missed (the hook can lose it when focus changes, say), the recording still ends: on Windows the runner checks the key's real state while it's held, and any single hold is capped at 60 seconds, then counts as released (the terminal says so). Let go and press again to talk.

The key hook is global, so the key also reaches the game and any window you're typing in (V toggles the camera view in Space Engineers by default). Unbind it in the game's controls, or pick a free key: `--ptt f13`, `--ptt ctrl_r`, or a side mouse button with `--ptt mouse4` / `mouse5`.

**Streaming (SteelSeries Sonar / OBS):** play the AI on its own channel so it gets its own OBS track. In Sonar, route nothing else to one channel (Aux or Media, say). Pass that channel's output with `--output-device "Sonar - Aux"` (check the exact name with `--list-audio-devices`). In OBS, add an *Application Audio Capture* or *Audio Output Capture* source for that Sonar channel, and turn on a separate track for it under *Advanced Audio Properties*. Shared-mode devices (MME, DirectSound, WASAPI) are the safest to pick. WDM-KS entries work only at the device's own sample rate.

| Option | Default | What it does |
|---|---|---|
| `--ptt <key>` | `v` | Push-to-talk: a letter, a key name (`f13`, `ctrl_r`, `caps_lock`, ...), or `mouse4`/`mouse5` |
| `--mic-device <n or name>` | system default | Microphone to record from |
| `--output-device <n or name>` | system default | Where spoken replies (and static) play; with `--require-ai-core` alone, only the static |
| `--list-audio-devices` | | Print input and output devices and exit |
| `--stt-model <name>` | `gpt-4o-mini-transcribe` | OpenAI transcription model; `whisper-1` works too |
| `--tts-provider <name>` | `openai` | `openai` (`gpt-4o-mini-tts`) or `elevenlabs` (needs `ELEVENLABS_API_KEY`; transcription still uses OpenAI) |
| `--tts-voice <name>` | `onyx` / ElevenLabs "George" | The voice: an OpenAI voice name (`onyx`, `ash`, `fable`, `verse`, ...), or an ElevenLabs voice id |
| `--tts-instructions <text>` | crisp, dry ship's AI | How OpenAI's `gpt-4o-mini-tts` acts the replies (tone, pacing, accent). Replaces the built-in delivery notes; ignored by `tts-1` models and ElevenLabs |
| `--tts-model <name>` | per provider | The speech model, e.g. `eleven_flash_v2_5` for lower latency on ElevenLabs |
| `--tts-speed <rate>` | provider pace | Speaking rate for replies, 1.0 is normal, e.g. `0.88` for a little slower. ElevenLabs takes 0.7–1.2, OpenAI 0.25–4.0; a value outside the active provider's range stops startup with an error |
| `--no-radio-fx` | radio FX on | Play replies clean (no sheen, no chirps). The effect is a wide 150–6000 Hz band with a gentle 2–5 kHz presence lift and light soft drive, a short resonant metallic comb blended under the dry voice and a faint ring-mod shimmer for the synthetic ship-AI sound, and a short, quiet comms chirp at the open and close of each reply. It runs chunk by chunk, so it doesn't delay streamed playback |
| `--voice-echo-chat` | off | Also post spoken replies (and voice error notices) in the in-game chat, as subtitles or a written transcript |

OpenAI bills transcription and speech per use on your API account; this is separate from the Claude plan that does the thinking.

### Background workers

Martin (the companion you talk to) stays on the radio; workers do the heavy jobs. Writing a programmable block script, flying a ship somewhere, a deep audit of a base or a long plan can take minutes. Instead of going quiet for that long, the companion hands the job to a **background worker**, says one short line ("On it, I'll call you when the script's ready") and is free for the next question. When the worker finishes, fails, or needs a decision, the companion tells you over the radio (or in chat without `--voice`), in its own voice.

Each worker is its own headless Claude Code process, started by the runner, with the game tools and a brief from the companion. Workers don't get the personality: they're dry specialists that report back, and the companion puts the news in its own words. There are four roles:

| Role | For | Access | Usually locks |
|---|---|---|---|
| `coder` | Writing and updating programmable block scripts (reads `se://pb-primer`; old code is backed up before each write) | write | the programmable block (and its grid) |
| `pilot` | Navigation, autopilot, docking, landing (reads the ship's notes first) | write | the ship or rover |
| `auditor` | Deep grid, resource or base audits | read | nothing, or a read lock |
| `planner` | Long planning and research | read | nothing |

- **No cap, no timer.** Start as many workers as you like. A worker runs until it's done, is cancelled ("cancel the docking job"), or the runner stops.
- **Locks.** A job that writes to a grid or a block locks it, so two workers never fight over the same ship or script. Read jobs share. If a target is taken, the companion tells you which job holds it. The locks are checked on every game write, not only when a job starts: while a pilot holds a ship, nobody else (the companion included) can set its thrusters, gyros or autopilot, and while a coder holds a programmable block nobody else can replace its script. The refusal names the job that holds it.
- **Read-only workers** (`auditor`, `planner`) can't change the game at all, and can't be given write access. They don't get the tools that write the AI's soul or ships' notes either.
- **Questions.** Before something risky (overwriting a script that isn't theirs, docking somewhere new), a worker asks. The companion passes the question on, and your answer goes back to the worker, which carries on where it stopped.
- **The announcement waits for the radio.** News never talks over you: it waits until you're not holding push-to-talk and nothing is being said. With `--require-ai-core`, workers keep working while you're out of range, and the news waits until the link is back ("While you were out of range, the hangar script compiled"). Several finished jobs are announced one at a time, oldest first.
- **Stopping the runner** (Ctrl+C) stops every worker's Claude process (on Windows the whole process tree, so no `claude.exe` is left behind) and turns off the autopilot and flight overrides on any ship a pilot was flying, every remote control and grid in turn, even if one of them fails. News that hasn't been announced yet is dropped.
- **Flight dead-man switch.** The plugin remembers which connection turned on each thrust override, gyro override and autopilot (through the flight tools, a remote control, or a generic block property or action). When that connection drops (a Claude process that crashed, was cancelled or restarted, or the runner stopping) or the plugin reloads, they're switched off, so a ship never keeps thrusting, spinning or flying for a controller that's gone. With `allowAutopilot` off, generic thrust and gyro override writes are refused too.
- Workers don't show on the HUD line; ask the companion ("what are the workers doing?") to hear their status.

Usage counts against your Claude plan per worker, like the companion's own turns. To run the companion on a faster model and keep the workers on Opus: `uv run se-mcp-runner --voice --model sonnet`.

### The AI core

With `--require-ai-core`, the AI is a physical thing in your world rather than a voice in your suit: it lives in a block named `[AI-CORE]` (set your own tag with `--ai-core-tag`) and you can only reach it over the antenna network. Before each message it checks the game:

1. A **working** block whose name contains `[AI-CORE]` is on a grid you or your faction own. A programmable block is the natural choice; any powered terminal block works.
2. You are **seated** on that grid (or on a ship docked to it), **or** your suit or ship **hears one of that grid's antennas**, directly or relayed through other antennas you own.

If either fails, Claude isn't asked. The HUD line turns into a red `COMMS LOST — NO LINK TO [AI-CORE]` for a few seconds (then back to `Listening`), with dead-channel static (with `--voice`), and `/ai` chat gets a `[No signal: ...]` line. Watch events are skipped while the link is down.

To set it up:
- **Build the core:** place a programmable block in your base and rename it, e.g. `Hab AI [AI-CORE]`. Keep it powered and undamaged. Turning it off or grinding it down cuts the AI off.
- **Add an antenna on the same grid:** turn it on with **broadcasting** enabled. Your suit hears it inside its broadcast radius, so set the radius to how far you want to roam (up to 50 km on a large grid). It's only "in range" while it's powered.
- **Go further with relays:** put antennas on your ships or on relay stations. When the base antenna reaches the relay and the relay reaches you, the link holds. The same rule as the HUD's antenna signals.
- `[AI-CORE]` grids are searched within the plugin's `maxRangeMeters`, so keep the core within that distance of where you play.

### What it can and can't do

- It has this project's game tools only, plus the crew tools for its workers. Claude Code's own tools (files, shell, web) are switched off, for the workers too, so it can't touch your PC. Its game tools are approved in advance, so it doesn't stop to ask permission. The plugin's settings still apply: `readOnly`, `allowWeapons` and the rest.
- It pre-warms its Claude process (and the game and crew MCP servers) in the background as soon as the game bridge first answers, so the first chat or voice turn doesn't wait for a cold start. No message is sent; if the warm-up fails, the first turn starts Claude as before. Workers still start only when Martin spawns one.
- It keeps one conversation going across play sessions (Claude Code auto-compacts when the context fills up). Type `/ai reset` to start a new one, or pass `--idle-reset-hours 3` to expire a session after 3 hours of quiet.
- It's told to keep replies to one or two short spoken sentences and ask before risky actions; personalities can't remove those rules. Pass `--radio` for tighter radio-callout replies, and to strip markdown before the text is posted.
- Its files live in `%AppData%\SpaceEngineers\SEMcp\runner\`: the personality, conversation id, and `claude-stderr.log`, which records errors from the Claude process. Set `SE_MCP_RUNNER_DIR` to move them. The system prompt is handed to Claude in a file (`--append-system-prompt-file`, removed when the process stops), so a long personality hits no command-line limit. If Claude reports a different model than `--model` asked for, the terminal warns that its flags didn't arrive.

### If it doesn't answer

- **Nothing happens after `/ai`:** check the runner's terminal. "Waiting for the game" means the plugin isn't reachable (is a world loaded?). If nothing shows up there either, check `chatPrefix` in the settings.
- **"Couldn't find the claude CLI on PATH":** install Claude Code, open a new terminal, or pass `--claude <path to claude.exe>`.
- **The AI goes back to `Listening` without an answer:** the runner's terminal and `claude-stderr.log` say why. Usually Claude Code isn't logged in, you've hit a usage limit, or an answer took longer than `--timeout`.

**Watches:** "tell me when the Red Ship's hydrogen is below 20%" makes it add a watch. A watch re-reads a game value every few seconds and wakes the AI when its test becomes true; the AI decides whether to tell you. Suit oxygen, hydrogen, energy and health warnings are on by default. Stored in `%AppData%\SpaceEngineers\SEMcp\watches.json`.

**Personality:** `%AppData%\SpaceEngineers\SEMcp\runner\SOUL.md` holds its name, personality, how it talks to you and what it has learned about you. Edit it, or tell it ("/ai be grumpier", "/ai call me Captain") and it rewrites the file. Old versions go to `old/`. Built-in personalities ([server/src/se_mcp/souls](server/src/se_mcp/souls)), switched with "/ai switch to the suit-ai soul":
- `default`: a capable, easy-going crewmate, no role-play.
- `suit-ai`: SAM-7, a company-issued Suit Assistance Module. Fully in-universe.
- `crewmate`: Vesper, an AI who is your partner by choice, with her own history and opinions. Fully in-universe.

Add your own `.md` there: a `> one-line description` near the top, a `Name: ...` line, and `## ` sections (the last is where it keeps notes about you). Safety rules (short replies, asking before risky actions) live in the runner, so a personality can't remove them.

## Director tools (scene staging)

A second, separate MCP server, `se-mcp-director`, for whoever sets up a scene: say a crash-landed starship on a planet for a recording. These are game-master tools, not abilities of anyone in the world.

| Tool | What it does |
|---|---|
| `director_status` | Whether director tools work right now and why not, the game mode, and the local blueprint folders |
| `paste_blueprint` | Spawn a local blueprint (`Blueprints\local\<name>`) or a grid copy with physics on every grid, owned by you. Place at a GPS, coordinates or ahead of you. Set gravity alignment, yaw/pitch/roll, ground snap and `sink_m`. The main grid can be static and renamed. The result warns about missing blocks and identifies any grid that still lacks physics |
| `list_phantom_grids` | Find accessible world grids without physics within the range limit. Shows each grid's name, id, block count, position and distance. Clipboard previews are excluded |
| `remove_grids` | Preview or remove whole world grids with or without physics by id or exact name. Defaults to `dry_run=True`. Set `include_subgrids=True` to follow mechanical connections, including saved links involving grids without physics. Protects clipboard previews and grids you occupy or control |
| `spawn_items` | Items into a block's inventory or your suit (`'5000 iron ore, 500 steel plate'`). Only what fits; the rest is reported |
| `wreck_blocks` | Damage blocks to an integrity %, apply damage points, deform armor, or remove blocks. Select by name, group, type, a sphere, or a seeded random pick. Type filters include `LightArmor`, `HeavyArmor` and `Armor` on both grid sizes. `dry_run` previews the selection. `[AI-CORE]` blocks and whole grids are protected unless you say otherwise. Up to 2000 blocks per call |
| `set_battery_charge` | Batteries to a % or MWh |
| `set_blocks_enabled` | Switch a whole ship (or a type, group or name match) on or off |
| `teleport_player` | Move your character to a GPS or coordinates, standing on the ground, facing somewhere |

**Not for the companion.** The in-game companion (Martin) and its workers can never see or call these: `se-mcp-runner` starts them with only the `space-engineers` server, which doesn't have the director tools under any setting, and their connection refuses every `director.*` call before it reaches the game. `se-mcp-director` itself refuses to start in a session the runner set up.

**Needs Creative.** All director calls except `director_status` require Creative mode or creative tools (Alt+F10 > Creative tools, available in singleplayer). The plugin's `readOnly` setting blocks world changes.

**Connect it** as its own MCP client entry. Claude Code in this folder gets it from [.mcp.json](.mcp.json) (`space-engineers-director`). Other clients:

```json
{ "mcpServers": { "space-engineers-director": {
    "command": "uv",
    "args": ["--directory", "C:/path/to/SE-MCP/server", "run", "se-mcp-director"] } } }
```

Use it next to the normal `space-engineers` server, which is still the one for looking around (`list_grids`, `screenshot`, `list_blocks`).

## Ship notes

One markdown file per ship in `%AppData%\SpaceEngineers\SEMcp\ships\<Ship Name>.md` (override with `SE_MCP_SHIP_NOTES`): custom scripts, odd layouts, habits. `se_status` and `ship_hud` point at unread notes, and `fly_to`, `dock`, `undock` and `land` stop once until they've been read.

## Developing

See [DEVELOPING.md](DEVELOPING.md) for how it's built, the hot-reload loop, adding a tool, testing, and which game DLLs to decompile to understand or extend it. [PLAN.md](PLAN.md) has the design and roadmap, and [protocol.md](protocol.md) the plugin's wire protocol.

## License

[MIT](LICENSE). Space Engineers is a trademark of Keen Software House; this project is not affiliated with or endorsed by Keen. It contains no game code or assets: it builds against your installed copy.
