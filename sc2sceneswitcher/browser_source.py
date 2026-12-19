"""Web server that shows post game stats as a browser source in OBS/Streamlabs."""

import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

from sc2sceneswitcher.exceptions import SetupError

LOG = logging.getLogger("sc2sceneswitcher")

# only listen locally, the streaming program runs on the same computer
HOST = "127.0.0.1"

PAGE = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>sc2sceneswitcher - last game</title>
<style>
  /* matches the "Last Game" text source: bold FreeMono, green with a black outline */
  body {
    margin: 0;
    background: transparent;
    overflow: hidden;
    color: #00ff00;
    font-family: "FreeMono", "Courier New", Courier, monospace;
    font-weight: bold;
    font-size: 36px;
    /* same line spacing as the text source, so a 4v4 (12 lines) fits in 420px */
    line-height: 0.97;
    text-shadow:
      -2px -2px 0 #000, 0 -2px 0 #000, 2px -2px 0 #000,
      -2px 0 0 #000, 2px 0 0 #000,
      -2px 2px 0 #000, 0 2px 0 #000, 2px 2px 0 #000;
  }
  #last-game[hidden] { display: none; }
  table { border-collapse: collapse; }
  .title, .info, td { white-space: pre; }
  td { padding: 0 2ch 0 0; }
  td:last-child { padding-right: 0; }
</style>
</head>
<body>
<div id="last-game" hidden>
  <div class="title">***** LAST GAME *****</div>
  <div class="info"><span id="map"></span> | <span id="length"></span></div>
  <table><tbody id="players"></tbody></table>
</div>
<script>
  const box = document.getElementById("last-game");
  const columns = ["result", "name", "race", "mmr", "apm"];
  let lastText = null;

  function addRow(tbody, className, values) {
    const row = tbody.insertRow();
    row.className = className;
    values.forEach((value, i) => {
      const td = row.insertCell();
      td.className = columns[i];
      td.textContent = value;
    });
  }

  function render(game) {
    if (!game) {
      box.hidden = true;
      return;
    }
    document.getElementById("map").textContent = game.map;
    document.getElementById("length").textContent = game.length;

    const rows = game.players.map((player) => [
      player.won ? "W" : "L",
      player.name,
      player.race,
      player.mmr + "MMR",
      player.apm + "APM",
    ]);
    // dashed lines above and below the players, as wide as each column
    const dashes = columns.map((_, i) =>
      "-".repeat(Math.max(...rows.map((row) => [...row[i]].length)))
    );

    const tbody = document.getElementById("players");
    tbody.replaceChildren();
    addRow(tbody, "separator", dashes);
    game.players.forEach((player, i) => addRow(tbody, player.won ? "win" : "loss", rows[i]));
    addRow(tbody, "separator", dashes);
    box.hidden = false;
  }

  async function update() {
    try {
      const response = await fetch("/lastgame.json", { cache: "no-store" });
      const text = await response.text();
      if (text !== lastText) {
        lastText = text;
        render(JSON.parse(text).last_game);
      }
    } catch (err) {
      // sc2sceneswitcher is not running, keep showing the last stats
    }
  }

  update();
  setInterval(update, 1000);
</script>
</body>
</html>
"""


class _Server(ThreadingHTTPServer):
    # on Windows SO_REUSEADDR lets a second program bind the same port, so a port that is already
    # in use would not be detected
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


class BrowserSource:
    """Serves the post game stats as a web page that can be added as a browser source.

    :param port: port to listen on
    """

    def __init__(self, port: int) -> None:
        self.port = port
        self.last_game: Optional[dict[str, Any]] = None
        self.server: Optional[_Server] = None

    @property
    def url(self) -> str:
        """URL of the post game stats page to use for the browser source."""
        return f"http://localhost:{self.port}/lastgame"

    def start(self) -> None:
        """Start the web server in a background thread."""
        browser_source = self

        class Handler(BaseHTTPRequestHandler):
            """Handles requests for the stats page."""

            def do_GET(self) -> None:  # pylint: disable=invalid-name
                """Serve the stats page or the stats data."""
                path = self.path.split("?")[0]
                if path == "/lastgame":
                    self.send_body(PAGE.encode("utf-8"), "text/html; charset=utf-8")
                elif path == "/lastgame.json":
                    body = json.dumps({"last_game": browser_source.last_game})
                    self.send_body(body.encode("utf-8"), "application/json")
                else:
                    self.send_error(404)

            def send_body(self, body: bytes, content_type: str) -> None:
                """Send a 200 response.

                :param body: response body
                :param content_type: value of the Content-Type header
                """
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # pylint: disable=W0622
                """Log requests at debug level as the page polls every second."""
                LOG.debug("Browser source: " + format, *args)

        try:
            self.server = _Server((HOST, self.port), Handler)
        except OSError as exp:
            raise SetupError(f"could not start browser source on port {self.port}: {exp}") from exp

        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        LOG.info("Post game stats browser source running at %s", self.url)

    def stop(self) -> None:
        """Stop the web server."""
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
