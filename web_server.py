import os
import http.server
import socketserver

from config import STATS_HTML_FILE


def start_web_server():
    port = int(os.getenv("PORT", 8000))

    try:
        os.chdir(os.path.dirname(os.path.abspath(__file__)))
    except Exception:
        pass

    class StatsHandler(http.server.SimpleHTTPRequestHandler):
        def _private_player_file(self):
            name = os.path.basename(self.translate_path(self.path))
            return name.startswith(("player_suits", "test_player_suits"))

        def do_HEAD(self):
            if self._private_player_file():
                return self.send_error(404)
            return super().do_HEAD()

        def do_GET(self):
            if self._private_player_file():
                return self.send_error(404)

            if self.path in ("/", "/health"):
                if os.path.exists(STATS_HTML_FILE):
                    self.path = "/" + STATS_HTML_FILE
                    return super().do_GET()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write("OK".encode("utf-8"))
                return
            return super().do_GET()

        def log_message(self, format, *args):
            pass

    try:
        with socketserver.TCPServer(("0.0.0.0", port), StatsHandler) as httpd:
            print(f"🌐 Веб-сервер запущен: 0.0.0.0:{port}", flush=True)
            httpd.serve_forever()
    except Exception as e:
        print(f"⚠️ Ошибка веб-сервера на порту {port}: {e}", flush=True)