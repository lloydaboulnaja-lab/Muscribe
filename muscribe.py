"""Muscribe — MIDI to Sheet Music Converter (single file).

Dependencies:
    pip install customtkinter pillow mido music21 pygame

Install LilyPond separately:
    https://lilypond.org/

Notes:
- Designed primarily for downloaded solo-piano MIDI files.
- Quantisation is configurable; inspect the result for expressive/swing music.
- The PDF render and the PNG preview render are separate LilyPond passes.
  A valid PDF counts as success even if PNG previews fail.
"""

from __future__ import annotations

import copy
import math
import queue
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from fractions import Fraction
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk
import mido
from PIL import Image
from music21 import beam as m21beam
from music21 import chord as m21chord
from music21 import clef as m21clef
from music21 import converter, environment, meter, metadata, note as m21note
from music21 import stream as m21stream
from music21 import tie as m21tie

try:
    import pygame
except ImportError:
    pygame = None


# ---------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------
# When packaged with PyInstaller, bundled files (the logo) are unpacked to
# sys._MEIPASS, while the lilypond folder sits next to Muscribe.exe.
if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
    # The app folder may not be writable, so save scores in Documents.
    OUTPUT_DIR = Path.home() / "Documents" / "Muscribe"
else:
    APP_DIR = Path(__file__).resolve().parent
    RESOURCE_DIR = APP_DIR
    OUTPUT_DIR = APP_DIR / "output"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
LOGO_PATH = RESOURCE_DIR / "assets" / "image.png"

BG, PANEL, DARK = "#090D14", "#151D2B", "#0F1724"
ACCENT, HOVER = "#4BC6B9", "#36A99E"
TEXT, MUTED, ERROR = "#F8FAFC", "#9CA3AF", "#F87171"

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")


def locate_lilypond():
    found = shutil.which("lilypond") or shutil.which("lilypond.exe")
    if found:
        return str(Path(found).resolve())
    candidates = [
        APP_DIR / "lilypond" / "bin" / "lilypond.exe",
        Path(r"C:\Program Files\LilyPond\bin\lilypond.exe"),
        Path(r"C:\Program Files (x86)\LilyPond\bin\lilypond.exe"),
        Path(r"C:\Program Files (x86)\LilyPond\usr\bin\lilypond.exe"),
        Path(r"C:\lilypond\bin\lilypond.exe"),
        Path.home() / "lilypond" / "bin" / "lilypond.exe",
    ]
    return next((str(p.resolve()) for p in candidates if p.is_file()), None)


LILYPOND = locate_lilypond()


# ---------------------------------------------------------------------
# MIDI-to-score conversion and LilyPond rendering
# ---------------------------------------------------------------------
RHYTHM_GRIDS = {
    "Off": None,
    "Gentle": (2,),
    "Balanced": (2, 3, 4),
    "Detailed": (2, 3, 4, 6, 8),
}


# Note lengths (in beats) that can be written as one plain or dotted note.
PLAIN_LENGTHS = {Fraction(x) for x in ("1/4", "1/2", "3/4", "1", "3/2", "2", "3", "4")}


def _output_file(output_base: Path, suffix: str) -> Path:
    # Appending avoids breaking filenames that contain dots.
    return Path(str(output_base) + suffix)


def _page_sort_key(path: Path):
    # Natural sort so page 2 comes before page 10.
    return [int(part) if part.isdigit() else part
            for part in re.split(r"(\d+)", path.name)]


def _clean_previous_render(output_base: Path) -> None:
    for suffix in (".ly", ".pdf", ".ps"):
        try:
            _output_file(output_base, suffix).unlink(missing_ok=True)
        except OSError:
            pass

    for path in output_base.parent.glob(f"{output_base.name}*.png"):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _ensure_time_signatures(score, fallback="4/4"):
    existing = [
        element for element in score.recurse()
        if isinstance(element, meter.TimeSignature)
    ]
    template = existing[0] if existing else meter.TimeSignature(fallback)
    parts = list(score.parts)

    if not parts:
        if not existing:
            score.insert(0, meter.TimeSignature(fallback))
        return

    for part in parts:
        part_signatures = [
            element for element in part.recurse()
            if isinstance(element, meter.TimeSignature)
        ]
        if not part_signatures:
            part.insert(0, meter.TimeSignature(template.ratioString))


def _safe_stem(stem):
    stem = re.sub(r"[^A-Za-z0-9._ -]+", "_", stem).strip(" .")
    return stem or "midi_score"


def _run_lilypond(lilypond, format_flags, output_base, ly_path, output_dir):
    """Run one LilyPond pass and return the completed process."""
    command = [
        lilypond,
        *format_flags,
        "-dno-point-and-click",
        "-o",
        str(output_base),
        str(ly_path),
    ]
    try:
        return subprocess.run(
            command,
            cwd=str(output_dir),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
            # Stop a console window flashing up when run as a packaged app.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("LilyPond timed out after 180 seconds.") from exc
    except OSError as exc:
        raise RuntimeError(f"Could not start LilyPond: {exc}") from exc


def _split_wide_parts(score, max_span=19):
    """Give wide-ranging parts a grand staff: notes below a natural split
    point move to a bass part, the rest stay in the top part. Parts whose
    range fits within max_span semitones are left untouched."""
    pitched_parts = [
        part for part in score.parts
        if any(list(n.pitches) for n in part.recurse().notes)
    ]
    # Files that already have more than one pitched track (for example a
    # separate right hand and left hand) are left as they are.
    if len(pitched_parts) > 1:
        return

    for part in list(score.parts):
        pitches = sorted({pitch.midi for n in part.recurse().notes for pitch in n.pitches})
        if not pitches or pitches[-1] - pitches[0] <= max_span:
            continue

        # Prefer a C as the split point that keeps the widest clearance
        # on both sides, so ledger lines stay minimal.
        split = None
        best_gap = 0
        for candidate in range(pitches[0] + 1, pitches[-1]):
            if candidate % 12:
                continue
            below = [p for p in pitches if p < candidate]
            above = [p for p in pitches if p > candidate]
            if not below or not above:
                continue
            gap = min(candidate - max(below), min(above) - candidate)
            if gap > best_gap:
                best_gap, split = gap, candidate
        # Middle C is the usual piano split, so use it when notes fall on
        # both sides of it. Otherwise keep the widest gap found above.
        if pitches[0] < 60 < pitches[-1]:
            split = 60
        if split is None:
            continue

        treble = m21stream.Part(id="treble")
        bass = m21stream.Part(id="bass")
        for n in part.recurse().notes:
            # Unpitched percussion (drum hits) carries no pitches; leave it in place.
            if not list(n.pitches):
                continue
            offset = n.getOffsetInHierarchy(part)
            lowest = min(p.midi for p in n.pitches)
            highest = max(p.midi for p in n.pitches)
            if lowest >= split:
                treble.insert(offset, copy.deepcopy(n))
            elif highest < split:
                bass.insert(offset, copy.deepcopy(n))
            else:
                top = m21chord.Chord(
                    [p.nameWithOctave for p in n.pitches if p.midi >= split]
                )
                bottom = m21chord.Chord(
                    [p.nameWithOctave for p in n.pitches if p.midi < split]
                )
                top.duration = bottom.duration = copy.deepcopy(n.duration)
                treble.insert(offset, top)
                bass.insert(offset, bottom)

        parts = list(score.parts)
        index = parts.index(part)
        score.remove(part)
        score.insert(index, treble)
        score.insert(index + 1, bass)


def _tidy_staves(score, divisors=None):
    """Rebuild each staff so it reads cleanly: one time signature, a clef
    that suits its notes and all staves running to the same length.
    With divisors given (any setting except Off), notes starting together
    become one chord, each chord lasts until the next one starts, small
    gaps after short (staccato) notes are filled, and every beat keeps to
    one grid (sixteenths or triplets) so each bar adds up exactly."""
    signatures = [ts for ts in score.recurse() if isinstance(ts, meter.TimeSignature)]
    ratio = signatures[0].ratioString if signatures else "4/4"
    parts = list(score.parts)
    if not parts:
        return score
    end = max(float(part.highestTime) for part in parts)
    # Finish on a full bar so every staff ends together.
    bar = float(meter.TimeSignature(ratio).barDuration.quarterLength)
    if bar > 0 and end % bar > 1e-6:
        end += bar - end % bar

    simplify = bool(divisors)
    if simplify:
        step = Fraction(1, max(d for d in divisors if d % 2 == 0))
        triplets = 3 in divisors
    tidy = m21stream.Score()
    for part in parts:
        events = [n for n in part.recurse().notes if list(n.pitches)]
        if not events:
            tidy.append(copy.deepcopy(part))
            continue

        raw = [
            (Fraction(float(n.getOffsetInHierarchy(part))).limit_denominator(96),
             Fraction(float(n.duration.quarterLength)).limit_denominator(96), n)
            for n in events
        ]

        grids = {}
        if simplify:
            # Choose sixteenths or triplets for each beat, whichever fits its notes best.
            by_beat = {}
            for onset, _, _ in raw:
                by_beat.setdefault(math.floor(onset), []).append(onset % 1)
            for beat, fracs in by_beat.items():
                duple = sum(abs(f - round(f / step) * step) for f in fracs)
                third = sum(abs(f - Fraction(round(f * 3), 3)) for f in fracs)
                grids[beat] = Fraction(1, 3) if triplets and third < duple else step

        def snap(point):
            if not simplify:
                return point
            beat = math.floor(point)
            grid = grids.get(beat, step)
            return beat + round((point - beat) / grid) * grid

        groups = {}
        for onset, length, n in raw:
            start = snap(onset)
            entry = groups.setdefault(start, [set(), []])
            entry[0].update(p.nameWithOctave for p in n.pitches)
            entry[1].append(length)

        onsets = sorted(groups)
        spans = []
        for i, onset in enumerate(onsets):
            names, lengths = groups[onset]
            finish = onset + max(lengths)
            if simplify:
                finish = snap(finish)
                if i + 1 < len(onsets):
                    space = onsets[i + 1] - onset
                    gap = space - (finish - onset)
                    # Cut overlaps, and fill a gap no longer than the note itself.
                    if gap < 0 or gap <= min(finish - onset, 1):
                        finish = onsets[i + 1]
                if finish <= onset:
                    finish = onset + grids.get(math.floor(onset), step)
                    if i + 1 < len(onsets):
                        finish = min(finish, onsets[i + 1])
            spans.append((onset, finish, sorted(names, key=lambda x: m21note.Note(x).pitch.midi)))

        staff = m21stream.Part(id=part.id)
        staff.insert(0, meter.TimeSignature(ratio))
        midis = sorted(p.midi for n in events for p in n.pitches)
        middle = midis[len(midis) // 2]
        staff.insert(0, m21clef.BassClef() if middle < 60 else m21clef.TrebleClef())

        def pieces(a, b):
            # Split at beat lines unless the length is one plain note value.
            if not simplify or (a % step == 0 and b % step == 0 and (b - a) in PLAIN_LENGTHS):
                return [(a, b)]
            cuts = [a] + [Fraction(x) for x in range(math.floor(a) + 1, math.ceil(b))] + [b]
            out = []
            for x, y in zip(cuts, cuts[1:]):
                if out and x == int(x) and y == int(y) and out[-1][0] == int(out[-1][0]) and out[-1][1] == x:
                    out[-1] = (out[-1][0], y)
                else:
                    out.append((x, y))
            return out

        def place(a, b, names):
            bits = pieces(a, b)
            for k, (x, y) in enumerate(bits):
                if names is None:
                    item = m21note.Rest()
                elif len(names) == 1:
                    item = m21note.Note(names[0])
                else:
                    item = m21chord.Chord(names)
                item.duration.quarterLength = y - x
                if names is not None and len(bits) > 1:
                    kind = "start" if k == 0 else "stop" if k == len(bits) - 1 else "continue"
                    item.tie = m21tie.Tie(kind)
                staff.insert(x, item)

        # Write the silences as rests so bars line up across the staves.
        filled = Fraction(0)
        for onset, finish, names in spans:
            if finish <= onset:
                continue
            if onset > filled:
                place(filled, onset, None)
            place(onset, finish, names)
            filled = max(filled, finish)
        total = Fraction(end).limit_denominator(96)
        if total > filled:
            place(filled, total, None)
        tidy.insert(0, staff)
    return tidy


def _patch_lilypond_header(ly_path, meta):
    # music21 writes the title into the \header block but silently drops
    # the composer, so put it back before LilyPond sees the file.
    text = ly_path.read_text(encoding="utf-8")
    # music21 includes lilypond-book-preamble.ly, which pushes the title
    # onto its own page and pins the music to the top of the next one.
    # Dropping the include gives a normal single-page score.
    text = re.sub(
        r"\s*\\include \"lilypond-book-preamble\.ly\"\n", "\n", text
    )
    # Let LilyPond's own automatic beaming group the notes.
    text = text.replace("\\autoBeamOff", "")
    composer = meta.composer if meta is not None else None
    if composer and "composer" not in text.split("\\score", 1)[0]:
        escaped = str(composer).replace("\\", "\\\\").replace('"', '\\"')
        text = text.replace(
            "\\header {", f'\\header {{\n composer = "{escaped}"', 1
        )
    ly_path.write_text(text, encoding="utf-8")


def _grid_fit(onsets, step):
    """Share of note starts that land within 3% of a step on the grid."""
    if step <= 0 or not onsets:
        return 0.0
    tolerance = step * 0.03
    hits = 0
    for tick in onsets:
        offset = tick % step
        if min(offset, step - offset) <= tolerance:
            hits += 1
    return hits / len(onsets)


def _normalise_midi_timing(midi_path, work_dir):
    """Some MIDI files (often recorded or exported from a sequencer) store a
    beat length that does not match the music, so every note looks like an
    odd fraction of a beat. If the notes clearly follow a steady grid of
    their own, rewrite the timing so that grid lines up with real beats.
    Returns the path to use: the original file, or a corrected copy."""
    midi = mido.MidiFile(str(midi_path))
    tpb = midi.ticks_per_beat
    onsets = []
    for track in midi.tracks:
        tick = 0
        for message in track:
            tick += message.time
            if message.type == "note_on" and message.velocity > 0:
                onsets.append(tick)
    onsets = sorted(set(onsets))
    if len(onsets) < 16:
        return midi_path

    # Already fits semiquavers or triplets of the stored beat: leave it alone.
    if max(_grid_fit(onsets, tpb / 4), _grid_fit(onsets, tpb / 3)) >= 0.8:
        return midi_path

    # Treat the most common short gap between notes as a semiquaver.
    gaps = [b - a for a, b in zip(onsets, onsets[1:]) if b - a >= tpb / 32]
    if not gaps:
        return midi_path
    counts = {}
    for gap in gaps:
        counts[gap] = counts.get(gap, 0) + 1
    base = max(counts, key=lambda g: sum(counts.get(g + d, 0) for d in (-1, 0, 1)))
    # Refine it using every gap that is close to a whole number of semiquavers.
    total = steps = 0
    for gap in gaps:
        k = round(gap / base)
        if 1 <= k <= 8 and abs(gap / base - k) <= 0.1:
            total += gap
            steps += k
    step = total / steps if steps else base
    if sum(abs(g / step - round(g / step)) <= 0.15 for g in gaps) / len(gaps) < 0.8:
        return midi_path  # no steady pulse, so don't guess

    # If the pulse is a normal note length of the stored beat (a semiquaver,
    # quaver, triplet and so on), the stored beat is right and the timing is
    # just loose. Leave that to the rhythm cleanup setting.
    ratio = step / (tpb / 4)
    for simple in (1 / 4, 1 / 3, 1 / 2, 2 / 3, 1, 4 / 3, 3 / 2, 2, 3, 4, 6, 8):
        if abs(ratio / simple - 1) <= 0.06:
            stored_step = tpb / 4 * simple
            near = sum(
                min(t % stored_step, stored_step - t % stored_step) <= 0.15 * stored_step
                for t in onsets
            )
            if near / len(onsets) >= 0.6:
                return midi_path

    # Follow the pulse through the piece. Each note start that sits close
    # to the grid re-anchors it, so slow drift does not build up; notes
    # that sit between grid points (like grace notes) are rounded only.
    new_step = tpb / 4
    anchors = []
    anchor_tick, anchor_index = onsets[0], 0
    last_index = 0
    for tick in onsets:
        raw = anchor_index + (tick - anchor_tick) / step
        index = round(raw)
        if abs(raw - index) <= 0.2:
            anchor_tick, anchor_index = tick, index
        if anchors and index < last_index:
            index = last_index
        last_index = index
        anchors.append((tick, index * new_step))
    # Start the music at the original first-note position on the new grid.
    shift = round(onsets[0] / step) * new_step
    anchors = [(t, n + shift) for t, n in anchors]

    def remap(tick):
        if tick <= anchors[0][0]:
            return round(tick / step * new_step)
        for (t0, n0), (t1, n1) in zip(anchors, anchors[1:]):
            if tick <= t1:
                if t1 == t0:
                    return round(n1)
                return round(n0 + (tick - t0) * (n1 - n0) / (t1 - t0))
        t_last, n_last = anchors[-1]
        return round(n_last + (tick - t_last) / step * new_step)

    beat = step * 4
    fixed = mido.MidiFile(type=midi.type, ticks_per_beat=tpb)
    for track in midi.tracks:
        timed = []
        started = {}
        tick = 0
        for message in track:
            tick += message.time
            new_tick = remap(tick)
            if message.type == "set_tempo":
                # Keep the real playing speed.
                message = message.copy(tempo=max(1, round(message.tempo * beat / tpb)))
            elif message.type == "note_on" and message.velocity > 0:
                started[(message.channel, message.note)] = new_tick
            elif message.type in ("note_off", "note_on"):
                begin = started.pop((message.channel, message.note), None)
                if begin is not None:
                    # Never let a note shrink to nothing.
                    new_tick = max(new_tick, begin + round(new_step / 2))
            timed.append((new_tick, message))
        timed.sort(key=lambda item: item[0])
        new_track = mido.MidiTrack()
        previous = 0
        for new_tick, message in timed:
            new_tick = max(new_tick, previous)
            new_track.append(message.copy(time=new_tick - previous))
            previous = new_tick
        fixed.tracks.append(new_track)

    Path(work_dir).mkdir(parents=True, exist_ok=True)
    fixed_path = Path(work_dir) / f"{_safe_stem(Path(midi_path).stem)}_timing.mid"
    fixed.save(str(fixed_path))
    return fixed_path


def convert_midi(
    midi_path,
    output_dir,
    rhythm_mode="Balanced",
    title=None,
    composer=None,
    lilypond_executable=None,
    progress=None,
):
    """Convert a MIDI file and render a PDF plus PNG preview pages."""
    midi_path = Path(midi_path).expanduser().resolve()
    output_dir = Path(output_dir).expanduser().resolve()

    if not midi_path.is_file():
        raise FileNotFoundError(f"MIDI file not found: {midi_path}")
    if midi_path.suffix.lower() not in {".mid", ".midi"}:
        raise ValueError("Choose a .mid or .midi file.")

    if lilypond_executable:
        candidate = Path(lilypond_executable).expanduser().resolve()
        lilypond = str(candidate) if candidate.is_file() else None
    else:
        lilypond = shutil.which("lilypond") or shutil.which("lilypond.exe")

    if not lilypond:
        raise RuntimeError(
            "LilyPond was not found. Install it and add it to PATH, "
            "or check its installation path."
        )

    if progress:
        progress("Reading MIDI notes…")

    source_path = _normalise_midi_timing(midi_path, output_dir)
    score = converter.parse(str(source_path))
    if not list(score.recurse().notes):
        raise ValueError("This MIDI file contains no notes to engrave.")

    if rhythm_mode not in RHYTHM_GRIDS:
        rhythm_mode = "Balanced"

    divisors = RHYTHM_GRIDS[rhythm_mode]

    # Quantize all parts together to keep their timing aligned.
    if divisors:
        if progress:
            progress(f"Cleaning rhythm ({rhythm_mode.lower()})…")

        score = score.quantize(
            quarterLengthDivisors=divisors,
            processOffsets=True,
            processDurations=True,
            inPlace=False,
            recurse=True,
        )

        # Prevent MIDI timing noise from turning a note into zero duration.
        minimum_length = 1.0 / max(divisors)
        for event in score.recurse().notes:
            if float(event.duration.quarterLength) <= 0:
                event.duration.quarterLength = minimum_length

    # Wide-ranging material reads much better on a grand staff.
    _split_wide_parts(score)

    _ensure_time_signatures(score)

    # With rhythm cleanup on, also merge notes into chords, fill small gaps
    # and keep every bar exact so LilyPond can break the lines.
    score = _tidy_staves(score, divisors)

    if score.metadata is None:
        score.metadata = metadata.Metadata()

    score.metadata.title = title or midi_path.stem
    if composer:
        score.metadata.composer = composer

    if progress:
        progress("Preparing notation…")

    # Creates measures, ties and beams after rhythmic cleanup.
    score = score.makeNotation(inPlace=False)

    # music21 sometimes leaves a beam open across bar lines, which stops
    # LilyPond from breaking the line, so the music runs off the page.
    # Clear its beams and let LilyPond beam the notes itself.
    for event in score.recurse().notes:
        event.beams = m21beam.Beams()

    output_dir.mkdir(parents=True, exist_ok=True)
    output_base = output_dir / f"{_safe_stem(midi_path.stem)}_score"
    ly_path = _output_file(output_base, ".ly")

    _clean_previous_render(output_base)

    if progress:
        progress("Writing LilyPond source…")

    # music21 runs its own LilyPond lookup while writing the source file;
    # point it at the binary this app already detected so they always agree.
    try:
        environment.set("lilypondPath", lilypond)
    except Exception:
        pass

    score.write("lilypond", fp=str(ly_path))

    if not ly_path.is_file() or ly_path.stat().st_size == 0:
        raise RuntimeError("music21 did not create the LilyPond source file.")

    _patch_lilypond_header(ly_path, score.metadata)

    # --- Pass 1: PDF. LilyPond's default output format is PDF, so no
    # format switch is needed. The --png switch alone would never produce
    # a PDF, which is why the two passes are kept separate. ---
    if progress:
        progress("Rendering PDF…")

    pdf_result = _run_lilypond(lilypond, [], output_base, ly_path, output_dir)

    pdf_path = _output_file(output_base, ".pdf")
    if not pdf_path.is_file() or pdf_path.stat().st_size == 0:
        details = (
            pdf_result.stderr or pdf_result.stdout or "No error details returned."
        ).strip()
        raise RuntimeError(
            f"LilyPond could not render the PDF "
            f"(exit code {pdf_result.returncode}).\n{details[-3500:]}"
        )
    if pdf_result.returncode != 0:
        # The PDF on disk is valid, so keep it; surface the warnings only.
        warning = (pdf_result.stderr or pdf_result.stdout or "").strip()
        if warning:
            print("Muscribe: LilyPond PDF warnings:", warning[-2000:])

    # --- Pass 2: PNG previews, independently. A preview failure must not
    # invalidate the PDF that already rendered successfully. ---
    if progress:
        progress("Rendering preview pages…")

    png_result = _run_lilypond(
        lilypond, ["--png"], output_base, ly_path, output_dir
    )

    png_paths = sorted(
        output_dir.glob(f"{output_base.name}*.png"),
        key=_page_sort_key,
    )
    if png_result.returncode != 0 or not png_paths:
        detail = (png_result.stderr or png_result.stdout or "").strip()
        if detail:
            print("Muscribe: PNG previews unavailable:", detail[-2000:])

    return {
        "score": score,
        "pdf_path": str(pdf_path),
        "png_paths": [str(path) for path in png_paths],
        "lilypond_path": str(ly_path),
        "rhythm_mode": rhythm_mode,
    }


# ---------------------------------------------------------------------
# MIDI inspection
# ---------------------------------------------------------------------
def inspect_midi(path):
    midi = mido.MidiFile(str(path))
    notes = sum(
        msg.type == "note_on" and msg.velocity > 0
        for track in midi.tracks for msg in track
    )
    return {"duration": midi.length, "tracks": len(midi.tracks),
            "notes": notes, "ticks_per_beat": midi.ticks_per_beat}


# ---------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------
class MetadataDialog(ctk.CTkToplevel):
    def __init__(self, parent, current, on_save):
        super().__init__(parent)
        self.title("Score Metadata")
        self.geometry("420x275")
        self.resizable(False, False)
        self.configure(fg_color=PANEL)
        self.transient(parent)
        self.grab_set()
        self.on_save = on_save

        ctk.CTkLabel(self, text="Score metadata", font=ctk.CTkFont(size=19, weight="bold"),
                     text_color=TEXT).pack(anchor="w", padx=20, pady=(20, 14))
        ctk.CTkLabel(self, text="Title", text_color=MUTED).pack(anchor="w", padx=20)
        self.title_entry = ctk.CTkEntry(self, width=375, fg_color=DARK)
        self.title_entry.pack(padx=20, pady=(4, 10))
        self.title_entry.insert(0, current.get("title", "Untitled Score"))
        ctk.CTkLabel(self, text="Composer", text_color=MUTED).pack(anchor="w", padx=20)
        self.composer_entry = ctk.CTkEntry(self, width=375, fg_color=DARK)
        self.composer_entry.pack(padx=20, pady=(4, 16))
        self.composer_entry.insert(0, current.get("composer", "Unknown Composer"))
        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(fill="x", padx=20)
        ctk.CTkButton(row, text="Cancel", fg_color="#354154",
                      command=self.destroy).pack(side="right", padx=(8, 0))
        ctk.CTkButton(row, text="Save", fg_color=ACCENT, hover_color=HOVER,
                      text_color="#071014", command=self.save).pack(side="right")

    def save(self):
        self.on_save({
            "title": self.title_entry.get().strip() or "Untitled Score",
            "composer": self.composer_entry.get().strip() or "Unknown Composer",
        })
        self.destroy()


class MuscribeApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("Muscribe — MIDI to Sheet Music")
        self.geometry("1100x740")
        self.minsize(850, 570)
        self.configure(fg_color=BG)

        self.events = queue.Queue()
        self.closing = False
        self.conversion_running = False
        self.midi_path = None
        self.pdf_path = None
        self.png_paths = []
        self.preview_images = []
        self.metadata = {"title": "Untitled Score", "composer": "Unknown Composer"}
        self.audio_ready = self.is_playing = self.is_paused = False

        self._init_audio()
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self.close_app)
        self.after(100, self._process_events)

    def _init_audio(self):
        if pygame is None:
            return
        try:
            pygame.mixer.init(frequency=44100, size=-16, channels=2, buffer=1024)
            self.audio_ready = True
        except Exception as exc:
            print("MIDI playback unavailable:", exc)

    def _build_logo(self, parent):
        """Show assets/image.png (beside this file), or fall back to text."""
        try:
            source = Image.open(LOGO_PATH)
            source.load()
        except Exception:
            ctk.CTkLabel(parent, text="Mus", font=ctk.CTkFont(size=26, weight="bold"),
                         text_color=TEXT).pack(side="left")
            ctk.CTkLabel(parent, text="cribe", font=ctk.CTkFont(size=26, weight="bold"),
                         text_color=ACCENT).pack(side="left")
            return
        height = 96
        width = round(source.width * height / source.height)
        if width > 226:  # stay inside the 270px sidebar
            width, height = 226, round(source.height * 226 / source.width)
        image = ctk.CTkImage(light_image=source, dark_image=source, size=(width, height))
        ctk.CTkLabel(parent, image=image, text="").pack(anchor="w")

    def _build_ui(self):
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        side = ctk.CTkFrame(self, width=270, fg_color=PANEL, corner_radius=0)
        side.grid(row=0, column=0, sticky="nsew")
        side.grid_propagate(False)

        logo = ctk.CTkFrame(side, fg_color="transparent")
        logo.pack(fill="x", padx=20, pady=(16, 16))
        self._build_logo(logo)

        self.select_button = ctk.CTkButton(side, text="Select MIDI File", height=40,
            fg_color=ACCENT, hover_color=HOVER, text_color="#061014",
            command=self.open_midi_file)
        self.select_button.pack(fill="x", padx=18, pady=(0, 10))
        self.info = ctk.CTkTextbox(side, height=125, fg_color=DARK,
                                   text_color=TEXT, font=ctk.CTkFont(size=11))
        self.info.pack(fill="x", padx=18, pady=(0, 10))
        self._set_info("Choose a MIDI file to inspect it.")
        ctk.CTkButton(side, text="Edit Score Metadata", fg_color="#354154",
                      command=self.edit_metadata).pack(fill="x", padx=18, pady=5)

        ctk.CTkLabel(side, text="RHYTHM CLEANUP", text_color=MUTED,
                     font=ctk.CTkFont(size=10, weight="bold")).pack(
                        anchor="w", padx=20, pady=(18, 5))
        self.rhythm = ctk.StringVar(value="Balanced")
        ctk.CTkOptionMenu(side, values=["Off", "Gentle", "Balanced", "Detailed"],
            variable=self.rhythm, fg_color="#354154", button_color=ACCENT,
            button_hover_color=HOVER).pack(fill="x", padx=18)
        ctk.CTkLabel(side, text="Balanced supports sixteenth notes and triplets.",
            text_color=MUTED, wraplength=225, justify="left",
            font=ctk.CTkFont(size=10)).pack(anchor="w", padx=20, pady=(5, 12))

        self.convert_button = ctk.CTkButton(side, text="Convert to Sheet Music", height=40,
            fg_color=ACCENT, hover_color=HOVER, text_color="#061014",
            command=self.start_conversion, state="disabled")
        self.convert_button.pack(fill="x", padx=18, pady=5)
        self.export_button = ctk.CTkButton(side, text="Export PDF", fg_color="#354154",
            command=self.export_pdf, state="disabled")
        self.export_button.pack(fill="x", padx=18, pady=5)

        audio = ctk.CTkFrame(side, fg_color=DARK, corner_radius=10)
        audio.pack(fill="x", padx=18, pady=(15, 8))
        ctk.CTkLabel(audio, text="MIDI Playback", text_color=TEXT).pack(pady=(9, 6))
        controls = ctk.CTkFrame(audio, fg_color="transparent")
        controls.pack(pady=(0, 10))
        self.play_button = ctk.CTkButton(controls, text="Play", width=85,
            fg_color="#354154", command=self.toggle_play, state="disabled")
        self.play_button.pack(side="left", padx=4)
        self.stop_button = ctk.CTkButton(controls, text="Stop", width=85,
            fg_color="#354154", command=self.stop_audio, state="disabled")
        self.stop_button.pack(side="left", padx=4)

        self.status = ctk.CTkLabel(side,
            text="Ready" if LILYPOND else "LilyPond not found — install it to render scores",
            text_color=ACCENT if LILYPOND else ERROR, wraplength=230,
            justify="left", font=ctk.CTkFont(size=10))
        self.status.pack(side="bottom", fill="x", padx=18, pady=15)

        main = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        main.grid(row=0, column=1, sticky="nsew", padx=12, pady=12)
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(1, weight=1)
        top = ctk.CTkFrame(main, fg_color=PANEL, corner_radius=10)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        ctk.CTkLabel(top, text="Sheet Music Preview",
            font=ctk.CTkFont(size=17, weight="bold"), text_color=TEXT).pack(
                anchor="w", padx=18, pady=13)
        self.preview = ctk.CTkScrollableFrame(main, fg_color=PANEL, corner_radius=10)
        self.preview.grid(row=1, column=0, sticky="nsew")
        self._clear_preview("No sheet music yet\n\nSelect a MIDI file and convert it.")

    def _set_info(self, text):
        self.info.configure(state="normal")
        self.info.delete("1.0", "end")
        self.info.insert("1.0", text)
        self.info.configure(state="disabled")

    def _status(self, text, error=False):
        self.status.configure(text=text, text_color=ERROR if error else ACCENT)

    def _clear_preview(self, text=""):
        for child in self.preview.winfo_children():
            child.destroy()
        self.preview_images.clear()
        if text:
            ctk.CTkLabel(self.preview, text=text, text_color=MUTED,
                font=ctk.CTkFont(size=14), justify="center").pack(
                    expand=True, fill="both", padx=20, pady=100)

    def open_midi_file(self):
        if self.conversion_running:
            return
        path = filedialog.askopenfilename(title="Choose a MIDI file",
            filetypes=[("MIDI files", "*.mid *.midi")])
        if not path:
            return
        try:
            stats = inspect_midi(path)
        except Exception as exc:
            messagebox.showerror("Invalid MIDI", f"Could not read this MIDI file:\n\n{exc}")
            return

        self.stop_audio()
        self.midi_path = str(Path(path).resolve())
        self.pdf_path = None
        self.png_paths = []
        self.metadata = {"title": Path(path).stem.replace("_", " ").replace("-", " "),
                         "composer": "Unknown Composer"}
        self.export_button.configure(state="disabled")
        self.convert_button.configure(state="normal")
        self._set_info(f"File: {Path(path).name}\nDuration: {stats['duration']:.1f} seconds\n"
            f"Tracks: {stats['tracks']}\nNotes: {stats['notes']}\n"
            f"Ticks per beat: {stats['ticks_per_beat']}")
        self._clear_preview("MIDI loaded. Choose rhythm cleanup and convert.")
        self._status(f"Loaded {Path(path).name}")
        if self.audio_ready:
            try:
                pygame.mixer.music.load(self.midi_path)
                self.play_button.configure(state="normal", text="Play")
                self.stop_button.configure(state="normal")
            except Exception as exc:
                self.play_button.configure(state="disabled")
                self.stop_button.configure(state="disabled")
                print("MIDI playback load failed:", exc)

    def edit_metadata(self):
        if not self.midi_path:
            messagebox.showinfo("No MIDI selected", "Select a MIDI file first.")
            return
        MetadataDialog(self, self.metadata, self.save_metadata)

    def save_metadata(self, values):
        self.metadata = values
        self._status("Score metadata updated")

    def start_conversion(self):
        if self.conversion_running:
            return
        if not self.midi_path:
            messagebox.showwarning("No MIDI selected", "Select a MIDI file first.")
            return
        if not LILYPOND:
            messagebox.showerror("LilyPond not found",
                "Install LilyPond and add its executable to PATH, then restart Muscribe.")
            self._status("LilyPond is required for PDF/PNG output", error=True)
            return

        self.conversion_running = True
        self.select_button.configure(state="disabled")
        self.convert_button.configure(state="disabled", text="Converting…")
        self.export_button.configure(state="disabled")
        threading.Thread(target=self._conversion_worker, args=(
            self.midi_path, dict(self.metadata), self.rhythm.get()), daemon=True).start()

    def _conversion_worker(self, midi_path, metadata, rhythm_mode):
        try:
            result = convert_midi(midi_path, OUTPUT_DIR, rhythm_mode,
                metadata.get("title"), metadata.get("composer"), LILYPOND,
                progress=lambda msg: self.events.put(("progress", msg)))
            self.events.put(("success", result))
        except Exception as exc:
            self.events.put(("error", str(exc)))
        finally:
            self.events.put(("finished", None))

    def _process_events(self):
        if self.closing:
            return
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "progress":
                    self._status(payload)
                elif kind == "success":
                    self.pdf_path, self.png_paths = payload["pdf_path"], payload["png_paths"]
                    if self.png_paths:
                        self.display_pages(self.png_paths)
                    else:
                        self._clear_preview("PDF created, but no PNG preview pages were produced.")
                    self.export_button.configure(state="normal")
                    self._status("Conversion complete")
                elif kind == "error":
                    self._status("Conversion failed", error=True)
                    messagebox.showerror("Conversion failed", payload[:3500])
                elif kind == "finished":
                    self.conversion_running = False
                    self.select_button.configure(state="normal")
                    self.convert_button.configure(state="normal" if self.midi_path else "disabled",
                                                  text="Convert to Sheet Music")
        except queue.Empty:
            pass
        self.after(100, self._process_events)

    def display_pages(self, paths):
        self._clear_preview()
        resample = getattr(Image, "Resampling", Image).LANCZOS
        for index, path in enumerate(paths, start=1):
            try:
                with Image.open(path) as file_image:
                    page = file_image.convert("RGB")
                width = min(950, max(420, self.preview.winfo_width() - 60))
                height = max(1, round(page.height * width / page.width))
                page = page.resize((width, height), resample)
                image = ctk.CTkImage(light_image=page, dark_image=page, size=(width, height))
                self.preview_images.append(image)
                frame = ctk.CTkFrame(self.preview, fg_color="transparent")
                frame.pack(fill="x", padx=12, pady=12)
                ctk.CTkLabel(frame, text=f"Page {index}", text_color=MUTED).pack(anchor="w")
                ctk.CTkLabel(frame, text="", image=image).pack(anchor="center")
            except Exception as exc:
                print(f"Could not preview {path}: {exc}")

    def toggle_play(self):
        if not self.audio_ready or not self.midi_path:
            return
        try:
            if self.is_playing:
                pygame.mixer.music.pause()
                self.is_playing, self.is_paused = False, True
                self.play_button.configure(text="Resume")
                self._status("Playback paused")
            elif self.is_paused:
                pygame.mixer.music.unpause()
                self.is_playing, self.is_paused = True, False
                self.play_button.configure(text="Pause")
                self._status("Playing MIDI")
            else:
                pygame.mixer.music.play()
                self.is_playing, self.is_paused = True, False
                self.play_button.configure(text="Pause")
                self._status("Playing MIDI")
        except Exception as exc:
            messagebox.showerror("Playback error", str(exc))

    def stop_audio(self):
        if self.audio_ready:
            try:
                pygame.mixer.music.stop()
            except Exception:
                pass
        self.is_playing, self.is_paused = False, False
        if hasattr(self, "play_button"):
            self.play_button.configure(text="Play")

    def export_pdf(self):
        if not self.pdf_path or not Path(self.pdf_path).is_file():
            messagebox.showerror("No PDF", "Convert a MIDI file successfully before exporting.")
            return
        name = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", self.metadata.get("title", "Muscribe Score"))
        name = name.strip(" .") or "Muscribe Score"
        destination = filedialog.asksaveasfilename(title="Export sheet music",
            defaultextension=".pdf", filetypes=[("PDF document", "*.pdf")],
            initialfile=f"{name}.pdf")
        if not destination:
            return
        try:
            shutil.copy2(self.pdf_path, destination)
            self._status("PDF exported successfully")
            messagebox.showinfo("Export complete", f"PDF saved to:\n{destination}")
        except Exception as exc:
            messagebox.showerror("Export failed", str(exc))

    def close_app(self):
        self.closing = True
        self.stop_audio()
        if self.audio_ready:
            try:
                pygame.mixer.quit()
            except Exception:
                pass
        self.destroy()


if __name__ == "__main__":
    MuscribeApp().mainloop()
