"""Record a short bug video: one continuous screen recording that visits each bug.

The video opens with a title card, then shows each bug: the page loads, a caption
explains the problem, the exact text or link is outlined in red, and for calculator
bugs the value is typed in first so viewers see the result break. It ends with a
summary card. Captions are drawn on the video and also written as an .srt file.

Recording follows the same safety rules as the calculator tests: every request other
than GET is blocked, form submission is disabled, nothing is clicked and no key is
pressed ("typing" sets the field's value one character at a time).
"""

from __future__ import annotations

import asyncio
import html
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from .models import Demo, Finding, Severity

WIDTH, HEIGHT = 1280, 720
CARD_URL = "http://bughunter.invalid/card"  # never reaches the network: answered by the recorder itself
CARD_MS = 3_500
SCENE_HOLD_MS = 4_500
TYPE_DELAY_MS = 220
# Two-part demos (a link, then the 404 it leads to; one claim, then the other) only make sense together.
PAIRED_CHECKS = {"broken-links", "ai-cross-page-contradiction"}
SEVERITY_COLOURS = {Severity.HIGH: "#f85149", Severity.MEDIUM: "#d29922", Severity.LOW: "#58a6ff"}

OVERLAY_JS = r"""
([top, caption, colour]) => {
  for (const id of ['__bh_top', '__bh_cap']) { const old = document.getElementById(id); if (old) old.remove(); }
  const make = (id, css, text) => {
    const el = document.createElement('div');
    el.id = id; el.textContent = text;
    el.style.cssText = 'position:fixed;left:0;right:0;z-index:2147483647;pointer-events:none;'
      + 'font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;' + css;
    document.documentElement.appendChild(el);
    return el;
  };
  const bar = make('__bh_top', 'top:0;padding:10px 24px;font-size:17px;font-weight:600;color:#fff;'
    + 'background:rgba(13,17,23,.9);border-bottom:4px solid ' + colour + ';', top);
  make('__bh_cap', 'bottom:0;padding:18px 32px 22px;font-size:25px;line-height:1.35;font-weight:600;'
    + 'color:#fff;background:rgba(13,17,23,.92);text-align:center;', caption);
}
"""

# Outline text (found with the browser's own find-in-page) or a link, and scroll it to the middle.
HIGHLIGHT_JS = r"""
([texts, link, dryRun]) => {
  const old = document.getElementById('__bh_box'); if (old) old.remove();
  if (window.__bhFollow) cancelAnimationFrame(window.__bhFollow);
  // Instant scroll: on sites with smooth scrolling, positions read right after a scroll are stale.
  const centre = (r) => window.scrollTo({ top: window.scrollY + r.top + r.height / 2 - window.innerHeight * 0.45,
                                          behavior: 'instant' });
  let target = null;  // something with getBoundingClientRect(): the link, or the found text's range
  if (link) {
    target = Array.from(document.querySelectorAll('a[href]')).find((el) => {
      const r = el.getBoundingClientRect();
      return el.href.replace(/\/$/, '') === link.replace(/\/$/, '') && r.width > 0 && r.height > 0;
    }) || null;
  } else {
    const sel = window.getSelection();
    for (const text of texts) {  // the whole quote first, then its parts
      sel.removeAllRanges();
      if (!window.find(text, false, false, true, false, false, false)) continue;
      const range = sel.getRangeAt(0).cloneRange();
      const r = range.getBoundingClientRect();
      if (r.width > 0 && r.height > 0 && r.height < window.innerHeight * 0.6) { target = range; break; }
    }
    sel.removeAllRanges();
  }
  if (!target || dryRun) return !!target;
  centre(target.getBoundingClientRect());
  const box = document.createElement('div');
  box.id = '__bh_box';
  box.style.cssText = 'position:fixed;z-index:2147483646;pointer-events:none;border:4px solid #f85149;'
    + 'border-radius:8px;box-shadow:0 0 0 9999px rgba(0,0,0,.25),0 0 24px rgba(248,81,73,.9);';
  document.documentElement.appendChild(box);
  const pad = 6;
  const follow = () => {  // keep the box on the text even if the page shifts (lazy images, banners)
    const r = target.getBoundingClientRect();
    box.style.left = `${r.left - pad}px`; box.style.top = `${r.top - pad}px`;
    box.style.width = `${r.width + pad * 2}px`; box.style.height = `${r.height + pad * 2}px`;
    window.__bhFollow = requestAnimationFrame(follow);
  };
  follow();
  return true;
}
"""

FIELD_BOX_JS = r"""
(i) => {
  const el = document.querySelector(`[data-bh-field="${i}"]`);
  if (!el) return false;
  el.scrollIntoView({ block: 'center' });
  el.style.outline = '4px solid #d29922'; el.style.outlineOffset = '3px';
  return true;
}
"""

CARD_HTML = """<!doctype html><html><head><meta charset="utf-8"><style>
body{{margin:0;height:100vh;display:flex;flex-direction:column;justify-content:center;align-items:center;
background:#0d1117;color:#f0f6fc;font-family:system-ui,"Segoe UI",Roboto,sans-serif;text-align:center}}
h1{{font-size:54px;margin:0 60px 18px}} p{{font-size:26px;color:#8b949e;margin:6px 60px}}
.pill{{display:inline-block;margin:24px 8px 0;padding:8px 18px;border-radius:999px;font-size:22px;font-weight:700}}
.bar{{position:fixed;left:0;bottom:0;height:6px;background:#f85149;animation:grow {ms}ms linear forwards}}
@keyframes grow{{from{{width:0}}to{{width:100%}}}}
</style></head><body>{body}<div class="bar"></div></body></html>"""


@dataclass
class Scene:
    finding: Finding
    demo: Demo
    number: int = 0


@dataclass
class VideoResult:
    path: Path
    srt_path: Path
    mp4_path: Path | None = None
    shown: list[str] = field(default_factory=list)  # one line per scene that made it in
    skipped: list[str] = field(default_factory=list)  # scenes that couldn't be shown, and why


def plan_scenes(findings: list[Finding], max_scenes: int) -> list[Scene]:
    """Most severe first: one scene per finding, then a second (e.g. the other side of a contradiction)."""
    ordered = sorted([f for f in findings if f.demos], key=lambda f: (-f.severity, -f.weight))
    first = [Scene(f, f.demos[0]) for f in ordered]
    second = [Scene(f, f.demos[1]) for f in ordered if len(f.demos) > 1]
    scenes: list[Scene] = []
    for scene in first:
        if len(scenes) >= max_scenes:
            break
        scenes.append(scene)
        if scene.finding.check in PAIRED_CHECKS and len(scene.finding.demos) > 1 and len(scenes) < max_scenes:
            scenes.append(Scene(scene.finding, scene.finding.demos[1]))
    for scene in second:
        if len(scenes) >= max_scenes:
            break
        if not any(s.demo is scene.demo for s in scenes):
            scenes.append(scene)
    return scenes


def highlight_candidates(text: str) -> list[str]:
    """The whole quote, then its lines longest first: a quote can span elements the browser can't match whole."""
    whole = " ".join(text.split())
    lines = sorted({" ".join(line.split()) for line in re.split(r"\n|\s{2,}", text) if len(line.strip()) >= 4},
                   key=len, reverse=True)
    return list(dict.fromkeys([whole] + lines)) if whole else []


def short_title(title: str) -> str:
    return re.sub(r"\s*\((?:\d+[^)]*|[^)]*NaN[^)]*)\)$", "", title).strip()


def _card(body: str) -> str:
    return CARD_HTML.format(body=body, ms=CARD_MS)  # the moving bar keeps Chromium recording frames


def _srt_time(seconds: float) -> str:
    ms = int(round(max(seconds, 0) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


async def record_bug_video(
    findings: list[Finding],
    site: str,
    out_path: Path,
    *,
    total_issues: int | None = None,
    max_scenes: int = 8,
    signature: str | None = None,
    progress: Callable[[str], None] | None = None,
) -> VideoResult:
    from playwright.async_api import async_playwright

    from .browser_checks import _load
    from .widgets import HARNESS_JS

    planned = plan_scenes(findings, max_scenes * 2)  # spares, in case some can't be shown
    if not planned:
        raise ValueError("none of the findings can be shown on screen")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = out_path.parent / f".video-{out_path.stem}"
    result = VideoResult(out_path, out_path.with_suffix(".srt"))
    cues: list[tuple[float, float, str]] = []
    total = total_issues if total_issues is not None else len(findings)

    async def guard(route) -> None:  # same safety net as the calculator tests
        if route.request.method != "GET":
            await route.abort()
        else:
            await route.continue_()

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            # Rehearsal without the camera: drop scenes that can't be shown, so the video has no gaps
            # and its numbering is right.
            rehearsal = await browser.new_context(viewport={"width": WIDTH, "height": HEIGHT})
            await rehearsal.add_init_script(HARNESS_JS)
            await rehearsal.route("**/*", guard)
            page = await rehearsal.new_page()
            scenes: list[Scene] = []
            dropped: set[int] = set()
            for scene in planned:
                if len(scenes) >= max_scenes:
                    break
                first_half = scene.finding.demos[0]
                if scene.finding.check in PAIRED_CHECKS and scene.demo is not first_half and id(first_half) in dropped:
                    continue  # "…and it leads to a 404" makes no sense without the link before it
                if progress:
                    progress(f"Checking scene: {short_title(scene.finding.title)}")
                why = await _rehearse(page, scene.demo, _load)
                if why:
                    dropped.add(id(scene.demo))
                    result.skipped.append(f"{short_title(scene.finding.title)} ({scene.demo.url}): {why}")
                else:
                    scenes.append(scene)
            await rehearsal.close()
            if not scenes:
                raise ValueError("none of the bugs could be shown on screen: " + "; ".join(result.skipped[:3]))
            order: list[int] = []
            for scene in scenes:
                if id(scene.finding) not in order:
                    order.append(id(scene.finding))
                scene.number = order.index(id(scene.finding)) + 1
            bugs = len(order)

            context = await browser.new_context(
                viewport={"width": WIDTH, "height": HEIGHT},
                record_video_dir=str(tmp_dir),
                record_video_size={"width": WIDTH, "height": HEIGHT},
            )
            await context.add_init_script(HARNESS_JS)
            await context.route("**/*", guard)
            page = await context.new_page()
            # Cards are served from an internal address and opened like any page: Chromium doesn't
            # record set_content() on a fresh tab, so a title card made that way never shows up.
            card = {"html": ""}

            async def serve_card(route) -> None:
                await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=card["html"])

            await page.route(CARD_URL + "*", serve_card)

            async def show_card(body: str, n: int) -> None:
                card["html"] = _card(body)
                await page.goto(f"{CARD_URL}?{n}", wait_until="load")

            t0 = time.monotonic()

            def now() -> float:
                return time.monotonic() - t0

            # Title card.
            start = now()
            await show_card(f"<h1>{html.escape(site)}</h1><p>{bugs} bug{'s' if bugs != 1 else ''} worth fixing, "
                            f"shown one by one</p><p>Recorded {datetime.now():%d %b %Y}</p>", 1)
            await page.wait_for_timeout(CARD_MS)
            cues.append((start, now(), f"{site}: {bugs} bugs worth fixing"))

            shown_findings: list[Finding] = []
            for n, scene in enumerate(scenes, 1):
                if progress:
                    progress(f"Recording {n}/{len(scenes)}: {short_title(scene.finding.title)}")
                start = now()
                ok, why = await _play(page, scene, bugs, _load)
                if ok:
                    cues.append((start, now(), scene.demo.caption))
                    result.shown.append(f"{short_title(scene.finding.title)}: {scene.demo.url}")
                    if scene.finding not in shown_findings:
                        shown_findings.append(scene.finding)
                else:
                    result.skipped.append(f"{short_title(scene.finding.title)} ({scene.demo.url}): {why}")

            # Summary card.
            start = now()
            pills = "".join(
                f'<span class="pill" style="background:{SEVERITY_COLOURS[f.severity]}22;'
                f'color:{SEVERITY_COLOURS[f.severity]}">{html.escape(short_title(f.title)[:48])}</span>'
                for f in shown_findings[:6])
            more = f"<p>Full report: {total} issue{'s' if total != 1 else ''} in total</p>" if total else ""
            sign = f"<p style='color:#f0f6fc;margin-top:28px'>{html.escape(signature)}</p>" if signature else ""
            await show_card(f"<h1>Thanks for watching</h1><div>{pills}</div>{more}{sign}", 2)
            await page.wait_for_timeout(CARD_MS)
            cues.append((start, now(), f"Full report: {total} issues" + (f" · {signature}" if signature else "")))

            video = page.video
            await context.close()  # finishes writing the video
            recorded = Path(await video.path())
        finally:
            await browser.close()

    out_path.unlink(missing_ok=True)
    shutil.move(str(recorded), out_path)
    shutil.rmtree(tmp_dir, ignore_errors=True)
    result.srt_path.write_text(
        "\n".join(f"{i}\n{_srt_time(a)} --> {_srt_time(b)}\n{text}\n" for i, (a, b, text) in enumerate(cues, 1)),
        encoding="utf-8")
    result.mp4_path = await asyncio.to_thread(_to_mp4, out_path)  # ffmpeg takes seconds; keep the loop free
    return result


async def _rehearse(page, demo: Demo, load) -> str | None:
    """Can this scene be shown? Returns why not, or None."""
    error = await load(page, demo.url, 800)
    if error:
        return error
    if demo.field:
        found = await page.evaluate("() => window.__bh ? window.__bh.discover().fields : []")
        if not any(demo.field in (f["label"], f["name"], f["id"]) for f in found):
            return f"field '{demo.field}' not found"
        return None
    if demo.highlight or demo.link:
        if not await page.evaluate(HIGHLIGHT_JS, [highlight_candidates(demo.highlight), demo.link, True]):
            return f"couldn't find {'the link' if demo.link else repr(demo.highlight[:40])} on screen"
    return None


async def _play(page, scene: Scene, total: int, load) -> tuple[bool, str]:
    """Show one bug. Returns (shown, reason it couldn't be shown)."""
    demo, finding = scene.demo, scene.finding
    error = await load(page, demo.url, 800)
    if error:
        return False, error
    top = f"Bug {scene.number} of {total} · {finding.severity.label} · {short_title(finding.title)}"
    colour = SEVERITY_COLOURS[finding.severity]

    if demo.field:
        found = await page.evaluate("() => window.__bh ? window.__bh.discover().fields : []")
        target = next((f for f in found if demo.field in (f["label"], f["name"], f["id"])), None)
        if target is None:
            return False, f"field '{demo.field}' not found"
        await page.evaluate(OVERLAY_JS, [top, demo.caption, colour])
        await page.evaluate(FIELD_BOX_JS, target["index"])
        await page.wait_for_timeout(1200)
        value = demo.value or ""
        steps = [""] + [value[:i] for i in range(1, len(value) + 1)]
        for text in steps:  # looks like typing, but only sets the value: no key is pressed
            await page.evaluate("([i, v]) => window.__bh.set(i, v)", [target["index"], text])
            await page.wait_for_timeout(TYPE_DELAY_MS)
        await page.wait_for_timeout(700)

    if demo.highlight or demo.link:
        found_it = await page.evaluate(HIGHLIGHT_JS, [highlight_candidates(demo.highlight), demo.link, False])
        if not found_it and not demo.field:
            return False, f"couldn't find {'the link' if demo.link else repr(demo.highlight[:40])} on screen"
    await page.evaluate(OVERLAY_JS, [top, demo.caption, colour])
    await page.wait_for_timeout(SCENE_HOLD_MS)
    return True, ""


def _to_mp4(webm: Path) -> Path | None:
    """Also make an MP4 (plays everywhere, including Gmail previews) when ffmpeg is installed."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    mp4 = webm.with_suffix(".mp4")
    done = subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", str(webm), "-c:v", "libx264", "-pix_fmt",
                           "yuv420p", "-movflags", "+faststart", str(mp4)], capture_output=True)
    return mp4 if done.returncode == 0 and mp4.exists() else None
