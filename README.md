# EmotiBit OSC Visualizer - Improved Beat Detection

Real-time PPG (photoplethysmography) visualization and beat detection system for EmotiBit wearable sensors with OSC communication.

## Features

- **Real-time PPG visualization** with PyQt5/pyqtgraph
- **Enhanced beat detection** with adaptive thresholds and quality metrics
- **Dual display modes**: RAW (oscilloscope-like) and NORMALIZED (for Max/MSP)
- **Signal processing**: High-pass filtering (0.05Hz) and optional bandpass (0.5-8Hz)
- **OSC input/output**: Receives from EmotiBit, sends to Max/MSP or other software
- **CSV logging**: Records PPG_IR and heart rate data
- **Interactive controls**: XY sensitivity pad for beat detection tuning
- **Quality metrics**: Signal Quality Index (SQI) and beat quality scores
- **Multi-sensor support**: PPG (IR/GRN/RED), ACC, GYRO, MAG, EDA, temp, humidity

## Recent Improvements

### Watchdog Timebase Fix (2026-01-11) ✅

Fixed critical bug where watchdog compared different timebases:
- **Before**: Compared Unix time (~1.7 billion seconds) vs synthetic seconds (0-N)
- **After**: Both sides use wallclock time for accurate elapsed time calculation
- **Result**: Zero spurious resets during extended recordings (validated with 10-minute test)

See `improve_beat_detection2.md` for technical details.

### Validation Results

- **60-second test**: 57 beats detected, Q=1.00, 0.1% HR accuracy
- **10-minute test**: 7,504 samples, zero resets, excellent stability
- **Status**: Production ready ✅

See `FINAL_VALIDATION_REPORT.md` for complete analysis.

## Installation

```bash
pip install -r requirements_visualizer.txt
```

### Requirements
- Python 3.8+
- PyQt5
- pyqtgraph
- numpy
- scipy
- python-osc
- pandas (for analysis)
- matplotlib (for analysis)

## Usage

### Basic Usage

```bash
python osc_visualiser.py
```

### With CSV Logging (60 seconds)

```bash
python osc_visualiser.py --duration 60
```

### Without CSV Logging

```bash
python osc_visualiser.py --no-csv
```

### Custom Ports

```bash
python osc_visualiser.py --port 12346 --tx-port 8001
```

### Command-line Options

```
--host HOST           OSC receive host (default: 0.0.0.0)
--port PORT           OSC receive port (default: 12345)
--duration SEC        CSV logging duration in seconds (default: 60)
--no-csv              Disable CSV logging
--tx-host HOST        OSC transmit host (default: 127.0.0.1)
--tx-port PORT        OSC transmit port (default: 8000)
--tx-verbose          Show all OSC transmissions
--ppg-source [IR|GRN|RED]  PPG channel to use (default: IR)
```

## Configuration

### EmotiBit OSC Bridge Setup

1. Launch EmotiBit OSC Bridge
2. Configure to send OSC to `localhost:12345`
3. Ensure EmotiBit is connected and streaming

### Max/MSP Integration

The visualizer sends OSC to `localhost:8000` by default:

- `/ppg_ir` - PPG infrared signal (normalized or raw)
- `/hr` - Heart rate in BPM
- `/beat` - Beat pulse (1 on beat, 0 otherwise)
- `/acc` - Accelerometer XYZ
- `/gyro` - Gyroscope XYZ
- `/mag` - Magnetometer XYZ
- `/eda`, `/temp`, `/humidity`, etc.

## Beat Detection Parameters

### XY Sensitivity Pad
- **X-axis**: Detection sensitivity (left=sensitive, right=robust)
- **Y-axis**: Noise rejection (top=clean signal, bottom=noisy signal)

### Presets
- **Resting**: High sensitivity, clean signal
- **Normal**: Balanced settings
- **Active**: Robust detection, higher noise rejection
- **Noisy**: Maximum noise filtering

### Manual Parameters
- **Threshold k**: Peak detection threshold multiplier (0.05-1.00)
- **Window**: Adaptive threshold window in seconds (1.0-15.0)
- **Refractory**: Minimum time between beats in seconds (0.10-1.00)
- **Min Prominence**: Minimum peak prominence (0.05-1.00)
- **HR Range**: Physiological heart rate bounds (35-220 BPM)

## Signal Processing

### AC-Coupling (High-Pass Filter)
- Removes baseline drift and DC offset
- Cutoff: 0.05 Hz
- Always applied to beat detection stream
- Optional for display

### Bandpass Filter
- Enhances cardiac frequency range
- Range: 0.5-8 Hz
- 4th order Butterworth
- Optional for both detection and display

### Display Modes
- **RAW**: Shows signal as close to sensor output (like oscilloscope)
- **NORMALIZED**: RMS normalized to ±0.3 range (optimized for Max/MSP)

### OSC Output Modes
- **NORMALIZED**: RMS normalized values (default for Max/MSP)
- **RAW**: Direct ADC counts from sensor

## File Structure

```
Emotibit_Project3/
├── osc_visualiser.py              # Main application
├── improve_beat_detection2.md     # Technical fix documentation
├── FINAL_VALIDATION_REPORT.md     # Complete validation results
├── VALIDATION_RESULTS.md          # Initial 60s validation
├── requirements_visualizer.txt     # Python dependencies
├── README.md                      # This file
└── .gitignore                     # Git ignore rules
```

## Output Files

### CSV Logging
Format: `emotibit_ir_hr_YYYY-MM-DD_HH-MM-SS.csv`

Columns:
- `iso_time`: ISO 8601 timestamp
- `unix_time`: Unix timestamp (seconds)
- `ppg_ir`: PPG infrared value
- `hr_bpm`: Heart rate from EmotiBit device

### Console Output
Real-time beat detections:
```
[BEAT] t=123.45s | Q=1.00 | SQI=0.95 | HR=75.3 bpm
```

## Troubleshooting

### No Data Received
1. Check EmotiBit is connected and streaming
2. Verify EmotiBit OSC Bridge is running
3. Confirm OSC Bridge sends to correct port (12345)
4. Check firewall isn't blocking UDP traffic

### Poor Beat Detection
1. Ensure good sensor contact with skin
2. Try different presets (Resting, Normal, Active)
3. Enable bandpass filter for noisy signals
4. Adjust sensitivity via XY pad

### Port Already in Use
The visualizer will automatically try ports 12345-12354. If needed:
```bash
python osc_visualiser.py --port 12346
```

## Technical Details

### Signal Processing Pipeline

```
Raw PPG → High-Pass Filter (0.05Hz) → [Optional Bandpass (0.5-8Hz)]
                                              ↓
                                       Beat Detector
                                              ↓
                                    Quality Assessment (SQI)
                                              ↓
                                    Heart Rate Calculation
```

### Beat Detection Algorithm

1. **Adaptive Threshold**: Uses MAD (Median Absolute Deviation)
2. **Peak Detection**: scipy.signal.find_peaks with prominence
3. **Refractory Period**: Prevents duplicate detections
4. **Physiological Gating**: Enforces HR bounds (35-220 BPM)
5. **Quality Scoring**: Combines prominence and timing consistency

### Quality Metrics

- **SQI (Signal Quality Index)**: 0.0-1.0, measures signal-to-noise ratio
- **Beat Quality**: 0.0-1.0, measures detection confidence
- Target: SQI > 0.6, Quality > 0.7 for reliable detection

## Validation

System validated with live EmotiBit data:
- 60-second test: 1,515 samples, 57 beats, 0.1% HR error
- 10-minute test: 7,504 samples, perfect continuity, zero resets

See `FINAL_VALIDATION_REPORT.md` for detailed results.

## Known Limitations

- Sample rate may vary (nominal 25Hz, actual ~12-25Hz depending on EmotiBit)
- Large baseline drift in signal (handled by high-pass filter)
- Initial ~10 seconds needed for sensor stabilization
- Beat detection convergence takes ~5-10 beats after startup

## License

Developed for EmotiBit sensor integration.

## Contributing

When reporting issues, please include:
- EmotiBit model and firmware version
- Python version and OS
- Console output or log files
- CSV data if relevant

## Credits

Developed with Claude Code (2026-01-11)
EmotiBit sensors by Connected Future Labs
