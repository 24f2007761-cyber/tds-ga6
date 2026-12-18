import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode

import requests
from google import genai
from google.genai import types
from playwright.sync_api import sync_playwright

BASE_URL = "https://exam.sanand.workers.dev"
QUESTION_ID = "q-night-chart-server"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
POLL_INTERVAL_SECONDS = 30
MAX_RUNTIME_SECONDS = int(os.environ.get("MAX_RUNTIME_SECONDS", "3300"))


def get_env_required(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return val


def check_status(email: str, quiz_sign: str) -> dict:
    resp = requests.get(
        f"{BASE_URL}/night-chart-status",
        params={"email": email, "quizSign": quiz_sign, "questionId": QUESTION_ID},
        headers={"User-Agent": USER_AGENT, "Cache-Control": "no-store"},
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json()


def collect_chart_evidence(chart_url: str, screenshot_dir: Path) -> tuple[dict, list[Path]]:
    """Open the interactive chart in headless Chromium, capture network/DOM/SVG/tooltips and hover screenshots."""
    evidence = {
        "page_text": "",
        "network_json": [],
        "chart_data_dump": {},
        "tooltip_samples": [],
        "svg_text": [],
        "svg_aria_titles": [],
    }
    hover_screenshots: list[Path] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 900}, user_agent=USER_AGENT)
        page = context.new_page()

        def on_response(r):
            try:
                ct = (r.headers.get("content-type") or "").lower()
                url = r.url
                if any(cdn in url for cdn in ("cdn.jsdelivr.net", "cdnjs.cloudflare.com", "unpkg.com")):
                    return
                if "application/json" in ct or "text/csv" in ct or "questionData" in url:
                    body = r.text()
                    if body and len(body) < 100000:
                        evidence["network_json"].append({"url": url[:200], "body": body[:20000]})
            except Exception:
                pass

        page.on("response", on_response)

        # Check if endpoint returns JSON wrapper or direct HTML/image
        resp = page.goto(chart_url, wait_until="networkidle", timeout=45000)
        content_type = (resp.headers.get("content-type") or "").lower() if resp else ""

        if "application/json" in content_type:
            try:
                payload = resp.json()
                evidence["raw_json"] = payload
                target = payload.get("url") or payload.get("launch_url") or payload.get("chart_url")
                if target:
                    if target.startswith("/"):
                        target = f"{BASE_URL}{target}"
                    page.goto(target, wait_until="networkidle", timeout=45000)
            except Exception as exc:
                evidence["json_parse_error"] = str(exc)

        page.wait_for_timeout(3000)
        base_path = screenshot_dir / "chart_base.png"
        page.screenshot(path=str(base_path), full_page=True)
        hover_screenshots.append(base_path)

        base_text = page.evaluate("() => document.body ? document.body.innerText : ''")
        evidence["page_text"] = base_text
        evidence["svg_text"] = page.evaluate(
            """() => Array.from(document.querySelectorAll('svg text, svg title'))
                .map(el => el.textContent.trim()).filter(Boolean)"""
        )
        evidence["svg_aria_titles"] = page.evaluate(
            """() => Array.from(document.querySelectorAll('[aria-label], [data-value], [data-y], title'))
                .map(el => ({
                    tag: el.tagName,
                    aria: el.getAttribute('aria-label'),
                    val: el.getAttribute('data-value') || el.getAttribute('data-y'),
                    text: (el.textContent || '').trim().slice(0, 100)
                }))
                .filter(x => x.aria || x.val || x.text).slice(0, 100)"""
        )

        # Try extracting data from common JS charting libraries if exposed
        evidence["chart_data_dump"] = page.evaluate(
            """() => {
                const out = {};
                try {
                    if (window.Chart) {
                        const canvases = Array.from(document.querySelectorAll('canvas'));
                        const byCanvas = canvases.map(c => window.Chart.getChart ? window.Chart.getChart(c) : null).filter(Boolean);
                        const byInst = window.Chart.instances ? Object.values(window.Chart.instances) : [];
                        const allCharts = byCanvas.length ? byCanvas : byInst;
                        if (allCharts.length) out.chartjs = allCharts.map(c => c.data);
                    }
                } catch {}
                try {
                    if (window.echarts) {
                        const els = Array.from(document.querySelectorAll('div, canvas')).map(el => window.echarts.getInstanceByDom(el)).filter(Boolean);
                        if (els.length) out.echarts = els.map(c => c.getOption());
                    }
                } catch {}
                try {
                    const plotlyEls = document.querySelectorAll('.js-plotly-plot');
                    if (plotlyEls.length) {
                        out.plotly = Array.from(plotlyEls).map(el => ({ data: el.data, layout: el.layout }));
                    }
                } catch {}
                try {
                    if (window.Highcharts && window.Highcharts.charts) {
                        out.highcharts = window.Highcharts.charts.filter(Boolean).map(c => ({
                            series: c.series.map(s => ({ name: s.name, data: s.data.map(p => ({ name: p.name, category: p.category, x: p.x, y: p.y })) }))
                        }));
                    }
                } catch {}
                try {
                    const scripts = Array.from(document.querySelectorAll('script:not([src])'))
                        .map(s => s.textContent).filter(t => t && t.length < 50000);
                    out.inline_scripts = scripts;
                } catch {}
                return out;
            }"""
        )

        # Hover across canvas/svg elements (including inside iframes) to capture dynamic tooltips
        box = page.evaluate(
            """() => {
                const el = document.querySelector('canvas, svg, #chart, .chart');
                if (!el) return null;
                const r = el.getBoundingClientRect();
                return { x: r.left, y: r.top, w: r.width, h: r.height };
            }"""
        )
        if not box:
            for frame in page.frames:
                if frame == page.main_frame:
                    continue
                try:
                    f_el = frame.frame_element()
                    f_rect = f_el.bounding_box()
                    if f_rect and f_rect["width"] > 20 and f_rect["height"] > 20:
                        box = {"x": f_rect["x"], "y": f_rect["y"], "w": f_rect["width"], "h": f_rect["height"]}
                        evidence["iframe_text"] = frame.evaluate("() => document.body ? document.body.innerText : ''")
                        break
                except Exception:
                    pass
        if box and box["w"] > 20 and box["h"] > 20:
            seen_tips = set()
            base_bytes = base_path.read_bytes()
            last_shot_bytes = base_bytes
            steps = 28
            for y_frac in (0.85, 0.65, 0.45, 0.25):
                hy = box["y"] + box["h"] * y_frac
                for i in range(steps + 1):
                    hx = box["x"] + (box["w"] * (i + 0.5)) / (steps + 1)
                    page.mouse.move(hx, hy)
                    page.wait_for_timeout(60)
                    cur_text = page.evaluate("() => document.body ? document.body.innerText : ''")
                    if cur_text != base_text:
                        diff_lines = [line for line in cur_text.splitlines() if line and line not in base_text]
                        tip_str = " | ".join(diff_lines[:5])
                        if tip_str and tip_str not in seen_tips:
                            seen_tips.add(tip_str)
                            evidence["tooltip_samples"].append(tip_str)
                    if len(hover_screenshots) < 32:
                        shot_path = screenshot_dir / f"hover_{len(hover_screenshots)}.png"
                        shot_bytes = page.screenshot(path=str(shot_path))
                        if shot_bytes != last_shot_bytes and shot_bytes != base_bytes:
                            last_shot_bytes = shot_bytes
                            hover_screenshots.append(shot_path)
                        else:
                            shot_path.unlink(missing_ok=True)
            # Click-only tooltip fallback if hover yielded nothing new
            if not evidence["tooltip_samples"] and len(hover_screenshots) <= 1:
                hy = box["y"] + box["h"] * 0.6
                for i in range(16):
                    hx = box["x"] + (box["w"] * (i + 0.5)) / 16
                    page.mouse.click(hx, hy)
                    page.wait_for_timeout(80)
                    if len(hover_screenshots) < 20:
                        shot_path = screenshot_dir / f"click_{i}.png"
                        shot_bytes = page.screenshot(path=str(shot_path))
                        if shot_bytes != last_shot_bytes and shot_bytes != base_bytes:
                            last_shot_bytes = shot_bytes
                            hover_screenshots.append(shot_path)
                        else:
                            shot_path.unlink(missing_ok=True)

        # Also hover directly over discrete SVG bars/points if present
        svg_targets = page.locator("svg rect, svg circle")
        svg_count = min(svg_targets.count(), 24)
        if svg_count > 0:
            seen_tips = set(evidence["tooltip_samples"])
            base_bytes = base_path.read_bytes()
            last_shot_bytes = hover_screenshots[-1].read_bytes() if hover_screenshots else base_bytes
            for idx in range(svg_count):
                try:
                    svg_targets.nth(idx).hover(timeout=500, force=True)
                    page.wait_for_timeout(50)
                    cur_text = page.evaluate("() => document.body ? document.body.innerText : ''")
                    if cur_text != base_text:
                        diff_lines = [line for line in cur_text.splitlines() if line and line not in base_text]
                        tip_str = " | ".join(diff_lines[:5])
                        if tip_str and tip_str not in seen_tips:
                            seen_tips.add(tip_str)
                            evidence["tooltip_samples"].append(tip_str)
                    if len(hover_screenshots) < 36:
                        shot_path = screenshot_dir / f"svg_hover_{idx}.png"
                        shot_bytes = page.screenshot(path=str(shot_path))
                        if shot_bytes != last_shot_bytes and shot_bytes != base_bytes:
                            last_shot_bytes = shot_bytes
                            hover_screenshots.append(shot_path)
                        else:
                            shot_path.unlink(missing_ok=True)
                except Exception:
                    pass

        # Include stripped HTML snippet in case values are embedded in SVG/DOM attributes
        evidence["html_snippet"] = page.evaluate(
            """() => {
                const clone = document.documentElement.cloneNode(true);
                clone.querySelectorAll('style').forEach(s => s.remove());
                return clone.outerHTML.slice(0, 25000);
            }"""
        )

        browser.close()
    print(
        f"Evidence summary: network_json={len(evidence['network_json'])}, "
        f"svg_text={len(evidence['svg_text'])}, tooltips={len(evidence['tooltip_samples'])}, "
        f"screenshots={len(hover_screenshots)}"
    )
    return evidence, hover_screenshots


MODEL_CANDIDATES = [
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
]


def discover_fallback_models(client: genai.Client) -> list[str]:
    try:
        names = []
        for m in client.models.list():
            name = getattr(m, "name", "") or ""
            short = name.removeprefix("models/")
            if "gemini" in short and ("flash" in short or "pro" in short) and short not in MODEL_CANDIDATES:
                names.append(short)
        return names[:5]
    except Exception:
        return []


def extract_report_with_gemini(
    api_key: str, screenshots: list[Path], evidence: dict, last_feedback: str = ""
) -> dict:
    client = genai.Client(api_key=api_key)

    feedback_note = f"\nPrevious attempt feedback (fix these errors!): {last_feedback}\n" if last_feedback else ""
    prompt = (
        "You are extracting EXACT whole-dollar revenue data from an interactive chart for an automated grading task.\n"
        "Return ONLY a JSON object with this exact schema:\n"
        '{"assignment": "<the assignment ID shown on the chart>", "values": {"D01": 12345, "D02": 67890}}\n\n'
        "Rules:\n"
        "1. `assignment` must match the exact ID shown on the chart/page.\n"
        "2. `values` must map every date code (e.g., D01, D02, ...) to its EXACT whole-dollar integer revenue.\n"
        "3. Do NOT guess or round values if exact numbers appear in the hover tooltip screenshots, DOM/SVG text, HTML, or network/script data.\n"
        "4. Do NOT include any emails, tokens, or extra keys.\n"
        f"{feedback_note}\n"
        f"DOM/JS/Tooltip/Network Evidence:\n{json.dumps(evidence, ensure_ascii=False)[:60000]}"
    )

    contents = [types.Part.from_bytes(data=p.read_bytes(), mime_type="image/png") for p in screenshots]
    contents.append(prompt)

    last_err = None
    response = None
    for model_name in MODEL_CANDIDATES:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.0,
                ),
            )
            print(f"Extracted using model: {model_name}")
            break
        except Exception as exc:
            last_err = exc
            print(f"Model {model_name} failed: {exc}", file=sys.stderr)

    if response is None:
        for model_name in discover_fallback_models(client):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.0,
                    ),
                )
                print(f"Extracted using discovered model: {model_name}")
                break
            except Exception as exc:
                last_err = exc
                print(f"Discovered model {model_name} failed: {exc}", file=sys.stderr)

    if response is None:
        raise RuntimeError(f"All Gemini models failed. Last error: {last_err}")

    raw_text = (response.text or "").strip()
    if raw_text.startswith("```"):
        raw_text = raw_text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

    data = json.loads(raw_text)
    if not isinstance(data, dict) or "assignment" not in data or "values" not in data:
        raise ValueError(f"Invalid Gemini output structure: {data}")

    cleaned_values = {str(k): int(round(float(v))) for k, v in data["values"].items()}
    return {"assignment": str(data["assignment"]).strip(), "values": cleaned_values}


def write_and_push_artifacts(report: dict, repo_slug: str) -> str:
    root = Path(__file__).resolve().parent.parent

    (root / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (root / "README.md").write_text(
        "# TDS GA6 - Night Chart Report\n\n"
        "Automated extraction of interactive chart revenue data.\n"
        "See `report.json` for extracted values and `extract.txt` for the extraction method.\n",
        encoding="utf-8",
    )
    (root / "extract.txt").write_text(
        "Extraction Method:\n"
        "1. Polled the GA6 night-chart-status endpoint every 30 seconds.\n"
        "2. Once active, opened the interactive chart in headless Chromium via Playwright.\n"
        "3. Captured chart DOM/JS data, hover tooltips across the chart canvas/SVG, and a full-page screenshot.\n"
        "4. Used Gemini structured JSON extraction to parse the assignment ID and whole-dollar revenue values.\n"
        "5. Published report.json, README.md, and extract.txt in a single commit and submitted the commit permalink.\n",
        encoding="utf-8",
    )

    subprocess.run(["git", "config", "user.name", "github-actions[bot]"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], cwd=root, check=True)
    subprocess.run(["git", "add", "report.json", "README.md", "extract.txt"], cwd=root, check=True)
    has_changes = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=root).returncode != 0
    if has_changes:
        subprocess.run(["git", "commit", "-m", "Submit night chart report"], cwd=root, check=True)
        subprocess.run(["git", "pull", "--rebase", "origin", "main"], cwd=root, check=False)
        subprocess.run(["git", "push", "origin", "HEAD:main"], cwd=root, check=True)

    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root).decode("utf-8").strip()
    return f"https://github.com/{repo_slug}/blob/{sha}/report.json"


def submit_permalink(email: str, quiz_sign: str, permalink: str) -> dict:
    resp = requests.post(
        f"{BASE_URL}/night-chart-submit",
        json={"email": email, "quizSign": quiz_sign, "url": permalink},
        headers={"User-Agent": USER_AGENT, "Content-Type": "application/json"},
        timeout=30,
    )
    data = resp.json()
    if not resp.ok:
        raise RuntimeError(f"Submission failed ({resp.status_code}): {data}")
    return data


def set_github_output(name: str, value: str) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if out_path:
        with open(out_path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def main() -> int:
    email = get_env_required("STUDENT_EMAIL")
    quiz_sign = get_env_required("QUIZ_SIGN")
    gemini_api_key = get_env_required("GEMINI_API_KEY")
    repo_slug = os.environ.get("GITHUB_REPOSITORY", "24f2007761-cyber/tds-ga6").strip()

    start = time.time()
    attempts_this_window = 0
    window_locked = False
    last_feedback = ""
    print(f"Starting night-chart monitor for {repo_slug} (max {MAX_RUNTIME_SECONDS}s)...")

    while True:
        try:
            status = check_status(email, quiz_sign)
            score = status.get("score", 0)
            active = bool(status.get("active", False))
            print(f"[{time.strftime('%H:%M:%S UTC', time.gmtime())}] active={active}, score={score}")

            if score >= 1:
                print("Best score is already 1! Nothing left to do.")
                set_github_output("continue", "false")
                return 0

            if not active:
                attempts_this_window = 0
                window_locked = False
                last_feedback = ""

            if active and not window_locked and attempts_this_window < 5:
                attempts_this_window += 1
                qs = urlencode({"email": email, "quizSign": quiz_sign, "questionId": QUESTION_ID})
                chart_url = f"{BASE_URL}/questionData?{qs}"
                with tempfile.TemporaryDirectory() as tmpdir:
                    evidence, screenshots = collect_chart_evidence(chart_url, Path(tmpdir))
                    report = extract_report_with_gemini(gemini_api_key, screenshots, evidence, last_feedback)

                print(f"Extracted report (attempt {attempts_this_window}): {json.dumps(report)}")
                permalink = write_and_push_artifacts(report, repo_slug)
                print(f"Pushed commit permalink: {permalink}")

                time.sleep(4)
                result = submit_permalink(email, quiz_sign, permalink)
                print(f"Submission result: {json.dumps(result)}")
                last_feedback = json.dumps(result)
                if result.get("score", 0) >= 1:
                    print("Full marks achieved!")
                    set_github_output("continue", "false")
                    return 0
                if result.get("pending") or result.get("review"):
                    print("Server queued submission for review; stopping further attempts for this window.")
                    window_locked = True
        except Exception as exc:
            print(f"Error during check/submit cycle: {exc}", file=sys.stderr)

        elapsed = time.time() - start
        if elapsed + POLL_INTERVAL_SECONDS >= MAX_RUNTIME_SECONDS:
            utc_date = time.strftime("%Y-%m-%d", time.gmtime())
            should_continue = "true" if utc_date <= "2026-12-21" else "false"
            print(f"Reached max runtime window (date={utc_date}, continue={should_continue}); exiting cleanly.")
            set_github_output("continue", should_continue)
            return 0

        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
