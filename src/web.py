"""Local browser interface for the ANITS Prompt Automation Challenge."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from src.config import load_settings
from src.exceptions import AutomationError
from src.orchestrator import run_tasks
from src.security import safe_error_message
from src.utils.logger import configure_logging


PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ANITS Prompt Automation</title>
  <style>
    :root { color-scheme: light; --navy:#15324b; --blue:#226b9a; --cream:#f5f7f8; --line:#dce4ea; }
    * { box-sizing:border-box; }
    body { margin:0; font-family:Segoe UI,Arial,sans-serif; background:var(--cream); color:#1d2b36; }
    header { background:var(--navy); color:white; padding:24px 28px; }
    header h1 { margin:0; font-size:24px; }
    header p { margin:6px 0 0; opacity:.78; }
    main { max-width:980px; margin:24px auto; padding:0 18px 40px; }
    .card { background:white; border:1px solid var(--line); border-radius:10px; padding:22px; margin-bottom:18px; box-shadow:0 2px 12px rgba(21,50,75,.05); }
    .grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:16px; }
    label { display:block; font-weight:650; margin-bottom:7px; }
    select, textarea, input { width:100%; border:1px solid #bdcad4; border-radius:7px; padding:10px 12px; font:inherit; background:white; }
    textarea { min-height:110px; resize:vertical; }
    .checks { display:flex; gap:18px; flex-wrap:wrap; align-items:center; }
    .checks label { margin:0; font-weight:500; }
    .checks input { width:auto; }
    button { border:0; border-radius:7px; padding:11px 18px; background:var(--blue); color:white; font-weight:700; cursor:pointer; }
    button:disabled { opacity:.55; cursor:wait; }
    #status { margin-top:12px; min-height:22px; font-weight:650; }
    .error { color:#a12626; }
    .success { color:#28705a; }
    pre { white-space:pre-wrap; overflow-wrap:anywhere; background:#f7fafb; border:1px solid var(--line); border-radius:7px; padding:14px; }
    .files { display:flex; flex-wrap:wrap; gap:8px; }
    .files a { text-decoration:none; color:white; background:#4d697e; padding:8px 11px; border-radius:6px; }
    @media(max-width:700px) { .grid { grid-template-columns:1fr; } }
  </style>
</head>
<body>
  <header><h1>ANITS Prompt Automation</h1><p>Secure structured analysis for the three challenge tasks</p></header>
  <main>
    <section class="card">
      <form id="run-form">
        <div class="grid">
          <div>
            <label for="task">Tasks</label>
            <select id="task" name="task">
              <option value="all">All three tasks</option>
              <option value="1">Task 1 - E-Commerce</option>
              <option value="2">Task 2 - Medical</option>
              <option value="3">Task 3 - Quantum vs AI</option>
            </select>
          </div>
          <div>
            <label for="mode">Execution mode</label>
            <select id="mode" name="mode">
              <option value="mock">Offline mock</option>
              <option value="live">Live Gemini API</option>
            </select>
          </div>
        </div>
        <div style="margin-top:16px">
          <label for="context">Supplemental context (optional)</label>
          <textarea id="context" name="context" maxlength="4000" placeholder="Add domain context or constraints..."></textarea>
        </div>
        <div class="checks" style="margin-top:16px">
          <label><input type="checkbox" name="sequential"> Sequential execution</label>
          <label><input type="checkbox" name="no_cache"> Disable cache</label>
          <button id="run-button" type="submit">Run analysis</button>
        </div>
      </form>
      <div id="status" role="status"></div>
    </section>
    <section id="results" class="card" hidden>
      <h2 style="margin-top:0">Results</h2>
      <div id="files" class="files"></div>
      <h3>Execution metrics</h3>
      <pre id="metrics"></pre>
    </section>
  </main>
  <script>
    const form = document.getElementById("run-form");
    const button = document.getElementById("run-button");
    const status = document.getElementById("status");
    const results = document.getElementById("results");
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      button.disabled = true;
      status.className = "";
      status.textContent = "Running analysis...";
      results.hidden = true;
      const data = new FormData(form);
      const payload = {
        task: data.get("task"),
        mode: data.get("mode"),
        context: data.get("context") || null,
        sequential: data.has("sequential"),
        no_cache: data.has("no_cache")
      };
      try {
        const response = await fetch("/api/run", {
          method:"POST", headers:{ "Content-Type":"application/json" },
          body: JSON.stringify(payload)
        });
        const data = await response.json();
        if (!response.ok) {
          status.className = "error";
          status.textContent = data.error || "Execution failed.";
          return;
        }
        status.className = "success";
        status.textContent = "Completed " + data.tasks_completed.length + " task(s).";
        document.getElementById("metrics").textContent = JSON.stringify(data.metrics, null, 2);
        const files = document.getElementById("files");
        files.replaceChildren();
        data.generated_files.forEach((name) => {
          const a = document.createElement("a");
          a.href = "/reports/" + encodeURIComponent(name);
          a.textContent = name;
          a.download = name;
          files.appendChild(a);
        });
        results.hidden = false;
      } catch (error) {
        status.className = "error";
        status.textContent = "Could not complete the request.";
      } finally {
        button.disabled = false;
      }
    });
  </script>
</body>
</html>"""


_run_lock = threading.Lock()


class WebHandler(BaseHTTPRequestHandler):
    server_version = "ANITSWeb/1.0"
    reports_dir = Path("reports")

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/" or parsed.path == "/index.html":
            self._send_text(200, "text/html; charset=utf-8", PAGE)
            return
        if parsed.path.startswith("/reports/"):
            self._serve_report(parsed.path.removeprefix("/reports/"))
            return
        self._send_json(404, {"error": "Not found."})

    def do_POST(self) -> None:
        if urlparse(self.path).path != "/api/run":
            self._send_json(404, {"error": "Not found."})
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length <= 0 or content_length > 1_048_576:
                raise ValueError("Request body must be between 1 byte and 1 MB.")
            payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": str(exc)})
            return

        task_value = payload.get("task", "all")
        if task_value not in {"all", 1, 2, 3, "1", "2", "3"}:
            self._send_json(400, {"error": "Task must be all, 1, 2, or 3."})
            return
        task_ids = [1, 2, 3] if task_value == "all" else [int(task_value)]
        mode = payload.get("mode", "mock")
        if mode not in {"mock", "live"}:
            self._send_json(400, {"error": "Mode must be mock or live."})
            return
        context = payload.get("context")
        if context is not None and not isinstance(context, str):
            self._send_json(400, {"error": "Context must be a string or null."})
            return

        with _run_lock:
            try:
                settings = load_settings(
                    reports_dir_override=self.reports_dir,
                )
                if payload.get("no_cache") is True:
                    settings = settings.model_copy(update={"enable_cache": False})
                if payload.get("sequential") is True:
                    settings = settings.model_copy(update={"parallel_execution": False})
                configure_logging(settings.log_level)
                outcome = run_tasks(
                    settings,
                    task_ids=task_ids,
                    mock=mode == "mock",
                    user_context=context,
                    parallel=not payload.get("sequential", False),
                )
            except (AutomationError, ValueError) as exc:
                message = safe_error_message(exc) if isinstance(exc, AutomationError) else str(exc)
                self._send_json(400, {"error": message})
                return
            except Exception as exc:
                message = safe_error_message(exc)
                self._send_json(500, {"error": message})
                return

        generated = [path.name for path in outcome.generated_files]
        response = {
            "tasks_completed": outcome.tasks_completed,
            "generated_files": generated,
            "metrics": (
                outcome.metrics_report.model_dump(mode="json")
                if outcome.metrics_report is not None
                else None
            ),
        }
        self._send_json(200, response)

    def _serve_report(self, filename: str) -> None:
        name = Path(filename).name
        if name != filename or not name.endswith((".md", ".json")):
            self._send_json(404, {"error": "Report not found."})
            return
        path = self.reports_dir / name
        if not path.is_file():
            self._send_json(404, {"error": "Report not found."})
            return
        content_type = "text/markdown; charset=utf-8" if name.endswith(".md") else "application/json"
        self._send_text(200, content_type, path.read_text(encoding="utf-8"))

    def _send_text(self, status: int, content_type: str, text: str) -> None:
        encoded = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(encoded)

    def _send_json(self, status: int, payload: dict) -> None:
        text = json.dumps(payload, ensure_ascii=False)
        self._send_text(status, "application/json; charset=utf-8", text)

    def log_message(self, format: str, *args: object) -> None:
        super().log_message(format, *args)


def run_web_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8080,
    reports_dir: Path | str = Path("reports"),
) -> None:
    if not 1 <= port <= 65535:
        raise ValueError("Port must be between 1 and 65535.")
    reports_path = Path(reports_dir)
    WebHandler.reports_dir = reports_path
    server = ThreadingHTTPServer((host, port), WebHandler)
    print(f"ANITS web interface: http://{host}:{port}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    finally:
        server.server_close()
