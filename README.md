<div align="center">

![Stereoscapes](./app/static/assets/logo.png)

</div>

# Stereoscapes

A configurable web gallery and management studio for stereo photographs (Left-eye / Right-eye pairs), powered by FastAPI, OpenCV, Pillow, and SQLite.

## What is Stereophotography?

Stereophotography captures a scene as two slightly offset photographs—one from the **Left-eye** perspective and one from the **Right-eye** perspective (roughly 6–7 cm apart, similar to human interpupillary distance, often shot sequentially with a smartphone "cha-cha" step). When each eye sees only its corresponding image, your brain fuses them into a true 3D depth image.

You can view stereo pairs without glasses or VR headsets using **free-viewing**:

- **Parallel Viewing (`L | R`)**: The Left-eye image is on the left and the Right-eye image is on the right. Relax your gaze as if looking *through* the screen at a distant object so the center fused image snaps into 3D (works best at smaller image widths/zoom).
- **Cross-Eye Viewing (`R | L`)**: The Right-eye image is placed on the left and the Left-eye image on the right. Cross your eyes slightly in front of the screen until the two inner images overlap into 3D (great for larger monitors and fullscreen viewing).

Learn more:
- [Stereoscopy & Freeviewing (Wikipedia)](https://en.wikipedia.org/wiki/Stereoscopy#Freeviewing)
- [How to Free-View Stereoscopic Pairs (StereoSite)](https://stereosite.com/basic-tutorials/how-to-free-view-stereoscopic-pairs/)
- [Parallel vs Cross-Eye Viewing Tutorial (YouTube)](https://www.youtube.com/watch?v=ikvzroKPpgI)

## Features

- **Upload Tab**:
  - **Bulk Upload**: Upload mixed stereo images, stage them in a temporary directory (`data/temp_uploads/`), automatically group pairs by pixel/keypoint similarity + filename timestamp closeness, detect Left vs Right eye orientation via Essential Matrix pose recovery, and persist to SQLite.
  - **Sequential Scene Upload (L → R)**: Upload Left and Right images sequentially with optional label and caption.
  - **`imagedump/` Quick Import**: Inspect and process images placed in `imagedump/` in one click without modifying the original dump files.
- **Gallery Tab**:
  - **Single-Line Toolbar**: Search filter, Parallel (`L | R`) / Cross-Eye (`R | L`) mode toggle, horizontal alignment Guides, `L/R | File | EXIF` overlay toggles, **Master Zoom** slider (`25%–100%`) for comfortable cross-eyeing on large screens, **Gap** slider (`0–48px`), **L EXIF ↑/↓** sort, and confirmation-gated **Align All** & **Reset All**.
  - **Scene Cards**: Inline-editable **Label** and **Caption**, drag-and-drop `⋮⋮` reorder handle, per-scene **Toggle L-R**, **Auto-Align**, **Reset (0,0)**, **Fullscreen**, horizontal/vertical `±px` alignment sliders + 1px nudge buttons, and bottom-left filename / bottom-right EXIF timestamp overlays.
  - **Persistent UI Preferences**: Zoom, Gap, Guides, and `L/R | File | EXIF` overlay toggles persist in `localStorage`.
  - **Fullscreen Viewer**: Top bar with scene navigation, metadata overlay toggles, global Zoom slider, and Cross/Parallel mode; bottom bar with X/Y alignment sliders, Reset, Auto-Align, Guides, and Toggle L-R (`←`/`→`, `S`, `C`, `G`, `Esc`).
- **Logs & Config Tab**:
  - Live step-by-step pipeline logs (`logs/stereoscapes.log` + SQLite `processing_logs`), configurable matching/gallery settings with `i` hover tooltips, swift toggle animations switch, and **Reset to Best Defaults**.

## Setup & Run

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
./start.sh
```

Or run Uvicorn directly:

```bash
.venv/bin/uvicorn app.main:app --reload --port 8000
```

Open [http://localhost:8000](http://localhost:8000) in your browser.

## Tests

```bash
.venv/bin/pytest -v
```

## License

Licensed under the [Apache License 2.0](./LICENSE).
