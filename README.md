# MotecLogGenerator

Utility for generating MoTeC `.ld` files that can be opened in [MoTeC i2 Pro](https://www.motec.com.au/i2/i2overview/) from several external log formats.

The app now supports:
- Raw CAN bus logs with a matching DBC
- Generic CSV logs
- [COBB Accessport](https://www.cobbtuning.com/products/accessport) CSV logs
- AIM `.xrk` and `.xrz` telemetry logs

AIM support is implemented with [`libxrk`](https://github.com/m3rlin45/libxrk), a GitHub-hosted parser for AIM telemetry files.

## What Changed

- Added a cleaner desktop GUI with clearer layout and better input flow.
- Rebuilt the GUI around a dark, preview-first workflow with large plotting, trim/split controls, and batch metadata editing.
- Added GPS beacon placement with a primary start-finish beacon plus optional secondary split beacons in the generated `.ldx` sidecar.
- Added reusable track cut configs so a shared primary/secondary beacon layout can be saved to JSON and auto-applied to future files.
- Added optional satellite imagery behind the GPS beacon map for easier visual line placement.
- Added AIM `.xrk/.xrz` import support and conversion into MoTeC `.ld`.
- Added drag-and-drop file intake and per-file progress/status inside the file list.
- Made the file picker react to the selected input type so it filters for the right files automatically.
- Hardened the parsers so missing or malformed samples are skipped more gracefully.
- Improved Qt loading and export performance with cached preview assets, less copying during export, and faster segment/beacon processing paths.
- Added build files for Windows and macOS packaging with PyInstaller.

## Requirements

- Python 3.14 recommended
- Runtime dependencies from [requirements.txt](requirements.txt) for the legacy Tk app
- Optional Qt dependencies from [requirements-pyside6.txt](requirements-pyside6.txt) for the modern PySide6 app

Install runtime dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

## Running The App

Launch the legacy Tk GUI:

```bash
python motec_log_generator.py
```

The GUI lets you:
- Drag and drop files or folders directly into the queue
- Preview a selected file on a large graph that defaults to a detected speed channel
- Crop or split a session into two exported segments
- Batch-edit MoTeC metadata across multiple selected files
- Track status directly on each file row instead of using a console pane
- Provide a DBC only when CAN logs are involved
- Select a channel chart so matching names can assign quantity type and unit metadata during preview and export

## PySide6 App

A full PySide6 version of the app now lives in [motec_log_generator_qt.py](motec_log_generator_qt.py). The convenience launcher [pyside6_prototype.py](pyside6_prototype.py) opens that same Qt app. It includes:
- A dark floating-card interface with rounded controls and soft shadows
- A real file queue with drag-and-drop and automatic preview loading
- A large speed-preview graph with drag-to-edit segment ranges
- The split table workflow with `+`, `-`, auto split, reset, and `Make Files`
- Auto split defaults to the best detected drive state, RPM, or speed source instead of only relying on speed
- All MoTeC metadata fields in the editor panel
- A GPS beacon editor with one primary start-finish beacon plus any number of secondary split beacons
- Beacon list editing so you can select, replace, delete, or reorder secondary beacons while previewing laps
- Save and load reusable track cut JSON files so the same beacon layout can be applied to new sessions automatically
- Optional satellite imagery behind the GPS map for easier manual beacon placement
- Live conversion through the existing backend into `.ld` files

Install the optional Qt dependency:

```bash
python -m pip install -r requirements-pyside6.txt
```

Run the Qt app:

```bash
python motec_log_generator_qt.py
```

The existing launcher still works too:

```bash
python pyside6_prototype.py
```

You can preload specific files or run a short smoke test:

```bash
python motec_log_generator_qt.py examples/csv_sample.csv
python motec_log_generator_qt.py --quit-after-ms 1500
```

## CLI Usage

### CAN Bus Logs

```bash
python motec_log_generator.py /path/to/my/data/can_data.log CAN --dbc /path/to/my/data/car.dbc
```

### CSV Logs

```bash
python motec_log_generator.py /path/to/my/data/csv_data.csv CSV
```

The first column of the CSV file must be time in seconds.

### Accessport Logs

```bash
python motec_log_generator.py /path/to/my/data/accessport_data.csv ACCESSPORT
```

### AIM XRK/XRZ Logs

```bash
python motec_log_generator.py /path/to/my/data/session.xrk AIM
```

### Optional Output Path

Single-file mode:

```bash
python motec_log_generator.py /path/to/log.csv CSV --output /path/to/output/custom_name.ld
```

Directory mode:

```bash
python motec_log_generator.py /path/to/log_folder CSV --output /path/to/output_folder
```

### Metadata Options

```text
usage: motec_log_generator.py [-h] [--output OUTPUT] [--frequency FREQUENCY]
                              [--dbc DBC] [--driver DRIVER]
                              [--vehicle_id VEHICLE_ID]
                              [--vehicle_weight VEHICLE_WEIGHT]
                              [--vehicle_type VEHICLE_TYPE]
                              [--vehicle_comment VEHICLE_COMMENT]
                              [--venue_name VENUE_NAME]
                              [--event_name EVENT_NAME]
                              [--event_session EVENT_SESSION]
                              [--long_comment LONG_COMMENT]
                              [--short_comment SHORT_COMMENT]
                              log {CAN,CSV,ACCESSPORT,AIM}
```

If an AIM file contains session metadata, the converter will use it as a fallback when the equivalent MoTeC fields are left blank.

## Channel Chart

If your source channels are unitless or missing MoTeC-friendly metadata, you can supply a CSV chart with `channel_name`, `quantity_type`, and `unit` columns. Matching channel names are assigned that metadata before the `.ld` file is written. Unmatched channels keep their existing behavior.

A starter template is included at [examples/channel_unit_chart_template.csv](examples/channel_unit_chart_template.csv).

CLI example:

```bash
python motec_log_generator.py /path/to/log.csv CSV --unit-chart /path/to/channel_units.csv
```

## Building Desktop Artifacts

Build dependencies live in [requirements-build.txt](requirements-build.txt).

A dedicated build guide is also available in [BUILDING.md](BUILDING.md).

Install them:

```bash
python -m pip install -r requirements-build.txt
```

Build with the included PyInstaller spec file [motec_log_generator_qt.spec](motec_log_generator_qt.spec):

```bash
pyinstaller --noconfirm --clean motec_log_generator_qt.spec
```

Expected outputs:
- Windows: `dist/MotecLogGeneratorQt.exe`
- macOS: `dist/MotecLogGeneratorQt.app`

The Qt spec bundles the native `libxrk` pieces needed for AIM file support and uses the packaged macOS and Windows app icons.

## GitHub Actions Build

The workflow [build-binaries.yml](.github/workflows/build-binaries.yml) builds release artifacts on both platforms:
- Windows artifact: `MotecLogGeneratorQt-windows`
- macOS artifact: `MotecLogGeneratorQt-macos`

You can trigger it manually from the GitHub `Actions` tab with `workflow_dispatch`, or let it run automatically on pushes to `master` or `main` and on pull requests.

Manual run steps:
1. Push your branch to GitHub.
2. Open the repository on GitHub.
3. Open `Actions`.
4. Select `Build Desktop Artifacts`.
5. Click `Run workflow`.
6. Choose the branch and start the run.
7. Download the finished artifacts from the workflow summary page.

## macOS Deployment Notes

For local use, the generated `.app` is enough. If you want to distribute it outside your own machine, you will usually also want to:
- Code-sign the app bundle
- Notarize it with Apple

The spec file supports passing an `APPLE_CODESIGN_IDENTITY` environment variable if you want PyInstaller to sign during the build.

## Windows Deployment Notes

The generated `.exe` is intended as a standalone deliverable. If Windows SmartScreen is a concern for distribution, signing the executable with a code-signing certificate is still recommended. PyInstaller does not cross-compile Windows executables from macOS, so the real `.exe` needs to be built on Windows or through the included GitHub Actions workflow.

## Examples

Sample input files live in [examples](examples).

## Disclaimer

This work was produced for research purposes. It should not be used to circumvent MoTeC licensing requirements for their data loggers or i2 software.
