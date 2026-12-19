# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "httpx",
#     "imageio-ffmpeg",
#     "pillow",
#     "playwright==1.63.0",  # matches the cached copy; newer is a big download
#     "pygments",
#     "python-dotenv",
# ]
# ///
"""Build the ~2 minute Sentry challenge demo video for Offline SMS Buddy.

What it does:
  1. Narration: each scene's text is turned into speech with ElevenLabs.
     Audio is cached in video/build/audio, so re-runs don't spend credits.
  2. App scenes: starts the real app, pastes sample SMS in Chrome and takes
     screenshots (needs Ollama running).
  3. Slides: title, privacy code, cold vs warm numbers, outro.
  4. Sentry scenes: your screenshots from video/sentry_screens/
     (placeholder cards are used until you add them).
  5. Joins everything into video/build/offline-sms-buddy-sentry.mp4

Run from the project folder:
  video/build.sh                              # fast: no downloads (see build.sh)
  uv run video/make_video.py                  # full build, downloads packages
  uv run video/make_video.py --reuse-screens  # don't re-capture the app
  uv run video/make_video.py --silent         # preview without ElevenLabs

Settings (in .env):
  ELEVENLABS_API_KEY   required unless --silent
  ELEVENLABS_VOICE_ID  optional, default "George"
  ELEVENLABS_MODEL_ID  optional, default eleven_multilingual_v2
"""

import argparse
import hashlib
import io
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import shutil

import httpx
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
VIDEO_DIR = ROOT / "video"
BUILD = VIDEO_DIR / "build"
AUDIO_DIR = BUILD / "audio"
FRAMES_DIR = BUILD / "frames"
SCENES_DIR = BUILD / "scenes"
SENTRY_SCREENS = VIDEO_DIR / "sentry_screens"
OUTPUT = BUILD / "offline-sms-buddy-sentry.mp4"

W, H = 1920, 1080
BG = (15, 23, 42)  # dark navy
FG = (241, 245, 249)
MUTED = (148, 163, 184)
ACCENT = (139, 92, 246)  # Sentry-ish purple
PAD_SECONDS = 0.6  # silence after each scene's narration

def _find_ffmpeg() -> str:
    """Use $FFMPEG or ffmpeg on PATH; only fall back to the imageio-ffmpeg download."""
    found = os.getenv("FFMPEG") or shutil.which("ffmpeg")
    if found:
        return found
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


FFMPEG = _find_ffmpeg()

load_dotenv(ROOT / ".env")
VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID") or "JBFqnCBsd6RMkjVDRZzb"  # "George"
MODEL_ID = os.getenv("ELEVENLABS_MODEL_ID") or "eleven_multilingual_v2"

# Made-up sample messages. Never put real SMS in the video.
SCAM_SMS = (
    "Dear customer, your KYC is pending. Your account will be blocked today. "
    "Update now at http://kyc-update.xyz/login"
)
BILL_SMS = "Your electricity bill of Rs 840 is due on 15th. Pay via the official app."

# Sentry screenshots you take yourself: file name -> what to capture
# (The file names are historical: each entry says what the image really shows.)
SENTRY_SHOTS = {
    "models": "AI Agents Overview: agent runs, duration, qwen2.5:3b, tokens used",
    "agents_overview": "AI Agents Overview > Traces list (15.7 s first run, then ~4-6 s)",
    "trace_waterfall": "Issues: 'Expected problem: ollama_not_running' warnings",
}

# Screenshots taken with the browser bar showing: crop it (and the status bar) off.
SENTRY_CROP_TOP, SENTRY_CROP_BOTTOM = 45, 12


@dataclass
class Scene:
    key: str
    text: str
    visuals: list[str]  # frame names, or "sentry:<name>"


SCENES = [
    Scene(
        "intro",
        "My parents kept asking me: is this SMS real, and what should I do? "
        "So I built Offline SMS Buddy. It explains any SMS in simple words, "
        "using a small AI model that runs entirely on this laptop.",
        ["title", "app_home"],
    ),
    Scene(
        "scam",
        "Here's a typical scam. The app explains what it means, what to do, "
        "and what to watch out for. A rule-based check always adds this red "
        "scam warning, even if the model misses something.",
        ["app_scam_input", "app_scam_result"],
    ),
    Scene(
        "bill",
        "A genuine electricity bill gets a calm explanation, and no warning.",
        ["app_bill_result"],
    ),
    Scene(
        "privacy",
        "Monitoring an app like this is tricky. By default, Sentry would have "
        "captured the request to the model, and that request contains the SMS. "
        "So I switched off request bodies, AI inputs and outputs, and stack "
        "variables, and added filters that strip anything text-like. Sentry gets "
        "timings, token counts and error types. Never the message.",
        ["code_privacy"],
    ),
    Scene(
        "agents",
        "Every button press shows up in Sentry's AI Agents dashboard as an agent "
        "run, with the model, about two hundred and fifty tokens in and eighty "
        "out, and zero cost, because it all runs locally.",
        ["sentry:models"],
    ),
    Scene(
        "trace",
        "The traces explain the wait. The first run took almost sixteen seconds. "
        "The next ones took four to six. The model span shows why: four and a "
        "half seconds just loading the model, four reading the prompt, and only "
        "then seven writing the answer.",
        ["sentry:agents_overview", "numbers"],
    ),
    Scene(
        "errors",
        "When something breaks, the user sees a simple message, and I get a "
        "grouped warning in Sentry, one issue per kind of problem. "
        "No SMS, and no error text.",
        ["app_error", "sentry:trace_waterfall"],
    ),
    Scene(
        "lesson",
        "The big lesson: my parents paste one message when something looks "
        "wrong, not twenty in a row. So the slow first request is their normal "
        "experience. I'd never have seen that testing on my own warm machine. "
        "Next, I'll load the model when the app starts.",
        ["numbers"],
    ),
    Scene(
        "outro",
        "Offline SMS Buddy: private AI for the people we care about, with Sentry "
        "showing me where it's slow, and when it breaks. Thanks for watching!",
        ["outro"],
    ),
]


# ---------------------------------------------------------------- helpers


def run(cmd: list[str]) -> None:
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        sys.exit(f"Command failed: {' '.join(cmd[:4])} ...\n{p.stderr[-1500:]}")


def media_seconds(path: Path) -> float:
    p = subprocess.run([FFMPEG, "-i", str(path)], capture_output=True, text=True)
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", p.stderr)
    if not m:
        sys.exit(f"Could not read the length of {path}")
    h, mnt, s = m.groups()
    return int(h) * 3600 + int(mnt) * 60 + float(s)


def font(size: int, bold: bool = False, mono: bool = False):
    name = "DejaVuSansMono" if mono else "DejaVuSans"
    name += "-Bold.ttf" if bold else ".ttf"
    for d in ("/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/dejavu"):
        if Path(d, name).exists():
            return ImageFont.truetype(str(Path(d, name)), size)
    return ImageFont.load_default(size)


def canvas() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    img = Image.new("RGB", (W, H), BG)
    return img, ImageDraw.Draw(img)


def centered(draw, y, text, fnt, fill=FG):
    w = draw.textlength(text, font=fnt)
    draw.text(((W - w) / 2, y), text, font=fnt, fill=fill)


def fit_to_frame(src: Path | Image.Image, dst: Path) -> None:
    """Scale any image to fit 1920x1080 on the dark background."""
    img = src if isinstance(src, Image.Image) else Image.open(src)
    img = img.convert("RGB")
    img.thumbnail((W - 80, H - 80), Image.LANCZOS)
    frame, _ = canvas()
    frame.paste(img, ((W - img.width) // 2, (H - img.height) // 2))
    frame.save(dst)


# ---------------------------------------------------------------- narration


def tts_elevenlabs(text: str, out: Path) -> None:
    key = os.getenv("ELEVENLABS_API_KEY")
    if not key:
        sys.exit("ELEVENLABS_API_KEY is missing. Add it to .env, or use --silent.")
    r = httpx.post(
        f"https://api.elevenlabs.io/v1/text-to-speech/{VOICE_ID}",
        params={"output_format": "mp3_44100_128"},
        headers={"xi-api-key": key, "accept": "audio/mpeg"},
        json={
            "text": text,
            "model_id": MODEL_ID,
            "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
        },
        timeout=120,
    )
    if r.status_code != 200:
        sys.exit(f"ElevenLabs error {r.status_code}: {r.text[:300]}")
    out.write_bytes(r.content)


def silent_audio(text: str, out: Path) -> None:
    seconds = len(text.split()) / 2.6 + 0.3  # rough speaking pace
    run([FFMPEG, "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
         "-t", f"{seconds:.2f}", "-c:a", "libmp3lame", "-b:a", "128k", str(out)])


def narration(scene: Scene, index: int, silent: bool) -> Path:
    tag = "silent" if silent else f"{VOICE_ID}:{MODEL_ID}"
    digest = hashlib.sha1(f"{tag}|{scene.text}".encode()).hexdigest()[:10]
    out = AUDIO_DIR / f"{index:02d}_{scene.key}_{digest}.mp3"
    if out.exists():
        print(f"  audio  {scene.key:<8} cached")
        return out
    for old in AUDIO_DIR.glob(f"{index:02d}_{scene.key}_*.mp3"):
        old.unlink()  # text or voice changed
    (silent_audio if silent else tts_elevenlabs)(scene.text, out)
    print(f"  audio  {scene.key:<8} {media_seconds(out):5.1f} s")
    return out


# ---------------------------------------------------------------- slides


def make_title() -> None:
    img, d = canvas()
    centered(d, 360, "Offline SMS Buddy", font(110, bold=True))
    centered(d, 510, "Private, on-device AI that explains confusing SMS", font(46), MUTED)
    d.rectangle([(W / 2 - 160, 610), (W / 2 + 160, 616)], fill=ACCENT)
    centered(d, 660, "Monitored with Sentry, without sending a single SMS", font(40), ACCENT)
    img.save(FRAMES_DIR / "title.png")


def make_outro() -> None:
    img, d = canvas()
    centered(d, 380, "Offline SMS Buddy", font(96, bold=True))
    centered(d, 520, "Private AI for the people we care about", font(46), MUTED)
    centered(d, 620, "Errors + traces with Sentry  |  qwen2.5:3b on Ollama  |  Streamlit",
             font(36), ACCENT)
    img.save(FRAMES_DIR / "outro.png")


def make_code_slide() -> None:
    from pygments import highlight
    from pygments.formatters import ImageFormatter
    from pygments.lexers import PythonLexer

    source = (ROOT / "src/offline_sms_buddy/monitoring.py").read_text()
    m = re.search(r"\n( *data_collection=\{.*?\n *\},\n(?: *before_\w+=[^\n]*\n)*)", source, re.S)
    snippet = m.group(1) if m else "# data_collection block not found"
    snippet = "\n".join(line[8:] if line.startswith(" " * 8) else line
                        for line in snippet.rstrip().splitlines())
    png = highlight(snippet, PythonLexer(), ImageFormatter(
        font_name="DejaVu Sans Mono", font_size=34, line_numbers=False,
        style="monokai", image_pad=30))
    code = Image.open(io.BytesIO(png)).convert("RGB")
    code.thumbnail((W - 160, H - 260), Image.LANCZOS)

    img, d = canvas()
    centered(d, 60, "What Sentry is NOT allowed to see", font(60, bold=True))
    img.paste(code, ((W - code.width) // 2, 180))
    img.save(FRAMES_DIR / "code_privacy.png")


def make_numbers_slide() -> None:
    # Real numbers from the ollama.chat span attributes (qwen2.5:3b, local)
    rows = [
        ("", "First (cold)", "Later (warm)"),
        ("Total", "15.7 s", "6.6 s"),
        ("Loading the model", "4.6 s", "0.002 s"),
        ("Reading the prompt", "4.1 s", "0.6 s"),
        ("Writing the answer", "7.1 s", "6.0 s"),
        ("Tokens in / out", "253 / 102", "252 / 80"),
        ("Cost", "$0 (local)", "$0 (local)"),
    ]
    img, d = canvas()
    centered(d, 70, "What the traces showed", font(64, bold=True))
    cols = [300, 960, 1400]
    y = 230
    for i, row in enumerate(rows):
        f = font(44, bold=(i == 0 or row[0] == "Total"))
        for j, cell in enumerate(row):
            color = MUTED if i == 0 else (ACCENT if (j == 1 and i in (1, 2, 3)) else FG)
            d.text((cols[j], y), cell, font=f, fill=color)
        if i == 0:
            d.line([(240, y + 70), (W - 240, y + 70)], fill=MUTED, width=2)
        y += 100
    centered(d, H - 110, "From Sentry span attributes on ollama.chat", font(32), MUTED)
    img.save(FRAMES_DIR / "numbers.png")


def placeholder(name: str, dst: Path) -> None:
    img, d = canvas()
    d.rectangle([(160, 160), (W - 160, H - 160)], outline=ACCENT, width=6)
    centered(d, 380, "Sentry screenshot goes here", font(64, bold=True))
    centered(d, 500, SENTRY_SHOTS[name], font(38), MUTED)
    centered(d, 600, f"Save it as video/sentry_screens/{name}.png", font(38), ACCENT)
    img.save(dst)


def resolve_visual(name: str) -> tuple[Path, bool]:
    """Return a 1920x1080 frame for a visual, and whether it's a placeholder."""
    if not name.startswith("sentry:"):
        path = FRAMES_DIR / f"{name}.png"
        if not path.exists():
            sys.exit(f"Missing frame {path.name}. Run without --reuse-screens.")
        return path, False
    shot = name.split(":", 1)[1]
    out = FRAMES_DIR / f"sentry_{shot}.png"
    for ext in ("png", "jpg", "jpeg", "webp"):
        src = SENTRY_SCREENS / f"{shot}.{ext}"
        if src.exists():
            img = Image.open(src)
            img = img.crop((0, SENTRY_CROP_TOP, img.width, img.height - SENTRY_CROP_BOTTOM))
            fit_to_frame(img, out)
            return out, False
    placeholder(shot, out)
    return out, True


# ---------------------------------------------------------------- app capture


@contextmanager
def app_server(port: int, extra_env: dict[str, str]):
    """Run the real app. SENTRY_DSN is emptied so recording sends nothing."""
    streamlit = ROOT / ".venv/bin/streamlit"
    cmd = [str(streamlit)] if streamlit.exists() else ["uv", "run", "streamlit"]
    cmd += ["run", "src/offline_sms_buddy/app.py", "--server.port", str(port),
            "--server.headless", "true", "--browser.gatherUsageStats", "false",
            "--client.toolbarMode", "viewer"]  # hides the Deploy button
    env = {**os.environ, "SENTRY_DSN": "", **extra_env}
    proc = subprocess.Popen(cmd, cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                if httpx.get(f"http://localhost:{port}/_stcore/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(1)
        else:
            sys.exit(f"The app did not start on port {port}.")
        yield f"http://localhost:{port}"
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()


def ask(page, sms: str, shot_input: str | None = None, wait_for: str = "Simple Explanation"):
    box = page.locator("textarea")
    box.fill(sms)
    box.press("Control+Enter")  # make Streamlit register the text
    page.wait_for_timeout(800)
    if shot_input:
        page.screenshot(path=FRAMES_DIR / f"{shot_input}.png")
    page.get_by_role("button", name="Explain SMS").click()
    page.get_by_text(wait_for).first.wait_for(timeout=240_000)  # cold start can be slow
    page.wait_for_timeout(1500)


def scroll_to(page, text: str) -> None:
    page.get_by_text(text).first.evaluate("e => e.scrollIntoView({block: 'start'})")
    page.mouse.move(560, 315)
    page.mouse.wheel(0, -90)  # leave a little space above it
    page.wait_for_timeout(800)


def capture_app() -> None:
    from playwright.sync_api import sync_playwright

    print("  starting the app (Ollama must be running)...")
    with app_server(8601, {}) as ok_url, \
         app_server(8602, {"OLLAMA_HOST": "http://127.0.0.1:9"}) as broken_url, \
         sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": 1120, "height": 630}, device_scale_factor=1.75)

        page.goto(ok_url)
        page.get_by_text("Offline SMS Buddy").first.wait_for(timeout=60_000)
        page.wait_for_timeout(1500)
        page.screenshot(path=FRAMES_DIR / "app_home.png")

        print("  scam SMS (the first answer can take ~15 s)...")
        ask(page, SCAM_SMS, shot_input="app_scam_input")
        scroll_to(page, "This SMS may be a scam")
        page.screenshot(path=FRAMES_DIR / "app_scam_result.png")

        print("  bill SMS...")
        page.goto(ok_url)
        page.get_by_text("Offline SMS Buddy").first.wait_for(timeout=60_000)
        ask(page, BILL_SMS)
        scroll_to(page, "Simple Explanation")
        page.screenshot(path=FRAMES_DIR / "app_bill_result.png")

        print("  error screen (app pointed at a stopped Ollama)...")
        page.goto(broken_url)
        page.get_by_text("Offline SMS Buddy").first.wait_for(timeout=60_000)
        ask(page, BILL_SMS, wait_for="not running")
        page.screenshot(path=FRAMES_DIR / "app_error.png")
        browser.close()

    for name in ("app_home", "app_scam_input", "app_scam_result", "app_bill_result", "app_error"):
        path = FRAMES_DIR / f"{name}.png"
        fit_to_frame(path, path)


# ---------------------------------------------------------------- video


def build_scene(index: int, scene: Scene, audio: Path) -> tuple[Path, list[str]]:
    seconds = media_seconds(audio) + PAD_SECONDS
    frames, missing = [], []
    for v in scene.visuals:
        path, is_placeholder = resolve_visual(v)
        frames.append(path)
        if is_placeholder:
            missing.append(v.split(":", 1)[1])

    each = seconds / len(frames)
    listing = SCENES_DIR / f"{index:02d}_{scene.key}.txt"
    lines = []
    for f in frames:
        lines += [f"file '{f.as_posix()}'", f"duration {each:.3f}"]
    lines.append(f"file '{frames[-1].as_posix()}'")  # concat needs the last one twice
    listing.write_text("\n".join(lines) + "\n")

    out = SCENES_DIR / f"{index:02d}_{scene.key}.mp4"
    run([FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", str(listing), "-i", str(audio),
         "-vf", "fps=30,format=yuv420p,fade=t=in:st=0:d=0.3",
         "-af", "apad", "-t", f"{seconds:.3f}",
         "-c:v", "libx264", "-preset", "medium", "-crf", "20",
         "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2", str(out)])
    return out, missing


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--reuse-screens", action="store_true", help="don't re-capture the app")
    ap.add_argument("--silent", action="store_true", help="silent preview, no ElevenLabs credits")
    args = ap.parse_args()

    for d in (AUDIO_DIR, FRAMES_DIR, SCENES_DIR, SENTRY_SCREENS):
        d.mkdir(parents=True, exist_ok=True)

    print("1/4 Narration")
    audio = [narration(s, i, args.silent) for i, s in enumerate(SCENES)]

    print("2/4 Slides")
    make_title(); make_outro(); make_code_slide(); make_numbers_slide()

    print("3/4 App screenshots")
    if args.reuse_screens:
        print("  reusing existing screenshots")
    else:
        capture_app()

    print("4/4 Video")
    parts, missing = [], []
    for i, (scene, a) in enumerate(zip(SCENES, audio)):
        part, miss = build_scene(i, scene, a)
        parts.append(part)
        missing += miss
    concat = SCENES_DIR / "all.txt"
    concat.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts))
    run([FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", str(concat), "-c", "copy",
         "-movflags", "+faststart", str(OUTPUT)])

    total = media_seconds(OUTPUT)
    print(f"\nDone: {OUTPUT.relative_to(ROOT)}  ({int(total // 60)}:{total % 60:04.1f})")
    if missing:
        print("\nStill using placeholder cards. Add these to video/sentry_screens/ and re-run "
              "with --reuse-screens:")
        for name in missing:
            print(f"  {name}.png  - {SENTRY_SHOTS[name]}")


if __name__ == "__main__":
    main()
