# Game Perf Profile

**Perf Profile** keeps the latest **30 minutes** of captured play for each
game. Use it to answer questions after you quit. Did the frame rate meet your
target? Was a slowdown a single hitch or a long stretch of slow frames? How
much power did the GPU draw?

## Find a recording

1. In [Game Library](game-library.md), enable **Wrap this game** and choose
   **Adaptive** or a fixed tier. Leave **In game → Capture telemetry** on.
   A change to this switch takes effect on the next launch.
2. Play the game. After it closes, use **Filters → Recording → Recorded**
   to find games with saved data.
3. Select a game and hover over **Perf Profile** next to **Play** for a
   summary. Click it to open the full view. **Back to Game Library** returns
   to the same selection.

<img src="../assets/perf-peek.png" width="335" alt="Hover preview for MOUSE showing 119 FPS, a 110 FPS 1% low, 257 W and estimated latency">

## Read the recording

![MOUSE: P.I. For Hire on Performance with a steady frametime line and a hitch near the end](../assets/perf-profile.png)

In this saved **MOUSE: P.I. For Hire** session, the median was **119 FPS**
against a **75 FPS** target. The **1% low** was **110 FPS**. One red dot near
the right edge of the graph is worth a closer look.

- **Frame rate** shows median FPS, 1% low, corresponding frametimes and the
  configured target. **This game** identifies a per-game target. **System-wide**
  means the game follows the default.
- **GPU and system** shows the median power, GPU clock, GPU and busiest CPU
  thread usage, GPU temperature and fan speed over the recording.
- **Frametime** reads left to right, ending at the newest frame. The line
  tracks the median in each interval. The band extends to the 99th percentile,
  the slowest 1% boundary. A red dot marks a frame that took at least 33.3 ms
  and at least twice the local median. The legend reports the worst frame when
  it exceeds the plotted range.

Switch on **Live** and choose **10 s**, **30 s** or **60 s** to see individual
frames at the end of the recording. With the game running, this view refreshes
once a second. On a saved recording it stays on the last frames.

![The final 60 seconds of the same recording with a cluster of slow frames about 48 seconds before the end](../assets/perf-frames.png)

Here the single dot in the overview resolves into a cluster of slow frames
about 48 seconds before the end. Most of the surrounding frames took about
8 ms. The tallest spikes extend beyond the chart scale.

## Read the fingerprint

Each spoke has its own scale. The label shows the measured value, and the
distance from the center shows how it compares with a reference. A green dot
is in range, a hollow amber dot is outside the range and gray has no threshold.

| Spoke | Measurement | Outer ring | In range |
| --- | --- | --- | --- |
| PWR | Median board power | Board power limit | Up to 60% of the limit |
| GPU | GPU load | 100% | No threshold |
| CPU | Busiest CPU thread | 100% | Up to 80% |
| FPS | Median FPS | Target FPS | At least 95% of target |
| LOW | 1% low FPS | Median FPS | At least 85% of median FPS |

![007 First Light with a 75 FPS target, 54 FPS median, 46 FPS 1% low and 99% GPU use](../assets/perf-007-detail.png)

In **007 First Light**, the GPU ran at **99%** while the median stayed below
target at **54 FPS**. The LOW spoke is still green because **46 FPS** is
within range relative to the median. The FPS spoke is amber because the
target was **75 FPS**.

The **frame-gen seen** label means the game used frame generation during
the recording. Where base-frame markers are available, frametimes track
rendered frames before frame generation. Otherwise the recorder uses the
game's Present cadence. A `~` before latency marks an estimate. See
[Latency and frame-generation FPS](latency-fg.md) for the timing sources.

## Short sessions

While a game is running, the fingerprint appears early and the view marks
it as settling. A saved session under **five minutes** shows **Warming up**
in place of the fingerprint. The measured values and graph remain available.

![Persona 4 Golden after 2.4 minutes with the warming-up indicator and the recorded frametimes](../assets/perf-warming.png)

## How the data is stored

The daemon records frametimes and one hardware sample per second while it
manages a wrapped game with telemetry capture enabled. The active recording
lives in `/run/penguin-burner/frame-history/`. On exit the daemon saves the
latest window to `/var/lib/penguin-burner/frame-history/<game>.ring`.
A new recording replaces that game's previous window.

The filename uses the launcher's game key with special characters escaped,
for example `steam%3A620.ring`. Each file belongs to the user who ran the game.
The archive directory restricts listing and the files are readable only by
their owner.

Frametimes use one byte per frame, with approximately 2% resolution between
1 and 250 ms. The recorder also stores per-second p50, p99 and p99.9 values.

Thanks to [@Ernold11](https://github.com/Ernold11) for
[per-game telemetry history](https://github.com/jpietek/PenguinBurner/pull/137).
