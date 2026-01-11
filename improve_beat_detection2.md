In your new EnhancedIRBeatDetector, last_beat_t is synthetic seconds since start (0…N/fs), not Unix time. So time.time() - 12.3 looks like “years” ⇒ watchdog thinks you’ve had no beats for ≥5 minutes and resets constantly.

Here’s the precise fix (minimal + safe) you can hand to your dev.

Fix watchdog timebase mismatch (exact edits)
A) Add a wallclock beat timestamp to Visualiser.__init__

Find in Visualiser.__init__ near these:

self.device_hr_latest = (None, 0.0)
self.local_hr_latest = (None, 0.0)


Add immediately after:

self.last_beat_wallclock = None  # time.time() of last detected beat (for watchdog)

B) Update wallclock beat timestamp when a beat is detected

In your code, beats are detected in _drain_queue() here:

if detected:
    # align marker to real arrival time
    bt = ts[i - start_idx]
    self.beat_times_for_plot.append(bt)
    self.beat_qualities_for_plot.append(quality)

    # fire OSC beat pulse immediately
    self._tx_beat()


Add this line inside that if detected: block (anywhere inside is fine):

self.last_beat_wallclock = time.time()


So the block becomes:

if detected:
    bt = ts[i - start_idx]
    self.beat_times_for_plot.append(bt)
    self.beat_qualities_for_plot.append(quality)

    self.last_beat_wallclock = time.time()  # IMPORTANT: watchdog uses wallclock

    self._tx_beat()

C) Replace the watchdog “no beat” calculation to use wallclock

Find your current _watchdog_check() section:

no_beat_for = None
if self.beat.last_beat_t is not None:
    no_beat_for = time.time() - self.beat.last_beat_t

if no_beat_for is None or no_beat_for > self.auto_rearm_minutes * 60:
    if self.beat.get_sqi() >= 0.4 and self.t_ir:
        self._reset_detector_full()
        print(
            f"[Watchdog] No beat for ≥{self.auto_rearm_minutes} min with SQI ok → reset."
        )


Replace that entire block with this:

# Use wallclock time for watchdog (beat.last_beat_t is synthetic seconds)
if self.last_beat_wallclock is not None:
    no_beat_for = time.time() - self.last_beat_wallclock
    if no_beat_for > self.auto_rearm_minutes * 60:
        if self.beat.get_sqi() >= 0.4 and self.t_ir:
            self._reset_detector_full()
            print(
                f"[Watchdog] No beat for ≥{self.auto_rearm_minutes} min with SQI ok → reset."
            )


✅ This prevents startup/reset loops and eliminates the “every few seconds” spam.

Two extra “make it bulletproof” edits (recommended)
D) Clear last_beat_wallclock when you reset the detector

In _reset_detector_full(), after you reset self.beat and filters, add:

self.last_beat_wallclock = None


Example:

self.signal_processor.reset_filters()
self._clear_beat_markers_only()
self.last_beat_wallclock = None

E) Clear it when switching PPG source

In _on_src_change() add:

self.last_beat_wallclock = None


So it doesn’t carry old state between IR/GRN/RED.

Why this fix is the correct one

EnhancedIRBeatDetector.last_beat_t is in synthetic seconds for RR/HR math.

The watchdog needs real elapsed wallclock time.

So you store both:

synthetic beat time (detector internal)

wallclock beat time (watchdog only)