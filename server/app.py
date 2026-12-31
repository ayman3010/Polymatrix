"""Main Flask application entry point."""

import os
import sys
import glob

# Add .pythonlibs to sys.path (used in dev environment)
_current_dir = os.path.dirname(os.path.abspath(__file__))
_project_root = os.path.abspath(os.path.join(_current_dir, ".."))
# app.py is launched from server/, but backtesting imports `server.backtesting.*`
# (and jobs spawn `python -m server.backtesting...` from the repo root).
if _project_root not in sys.path:
    sys.path.append(_project_root)
for _p in glob.glob(os.path.join(_project_root, ".pythonlibs", "lib", "python*", "site-packages")):
    if os.path.exists(_p) and _p not in sys.path:
        sys.path.append(_p)

from flask import Flask, jsonify, request, send_from_directory, send_file
from flask_cors import CORS
from _api import api_bp, markets_bp, events_bp, auth_bp
from _api.future_orders_api import future_orders_bp
from _api.bots_api import bots_bp
from _api.favorite_traders_api import favorite_traders_bp
from _api.model_replay_api import model_replay_bp
from _api.perf_api import perf_bp
from _api.probes_api import probes_bp
from _api.scorecard_api import scorecard_bp
from _api.bot_analysis_api import bot_analysis_bp
from _api.bot_trades_api import bot_trades_bp
from swagger import get_swagger_blueprint, get_swagger_spec, SWAGGER_URL, API_URL
import asyncio
import faulthandler
import gzip
import signal
import threading

app = Flask(__name__)
# `kill -USR1 <pid>` prints every thread's stack to stderr (for stalled syncs).
if hasattr(signal, "SIGUSR1"):
    faulthandler.register(signal.SIGUSR1, all_threads=True)
CORS(app, resources={r"/api/*": {"origins": "*"}})
from _middleware.public_mode import install_public_guard
install_public_guard(app)  # APP_PUBLIC=1 only (the box deploy)


@app.after_request
def gzip_json(response):
    """Gzip large JSON bodies; trader stats for a big wallet compress ~5x."""
    if (response.mimetype != "application/json" or response.direct_passthrough
            or response.status_code < 200 or response.status_code >= 300
            or "Content-Encoding" in response.headers
            or "gzip" not in request.headers.get("Accept-Encoding", "").lower()):
        return response
    body = response.get_data()
    if len(body) < 1024:
        return response
    response.set_data(gzip.compress(body, compresslevel=5))
    response.headers["Content-Encoding"] = "gzip"
    response.vary.add("Accept-Encoding")
    return response

# Swagger configuration
swaggerui_blueprint = get_swagger_blueprint()
app.register_blueprint(swaggerui_blueprint, url_prefix=SWAGGER_URL)

@app.route(API_URL)
def swagger_spec():
    return get_swagger_spec()

# Register API blueprints
from _api.backtesting_api import backtesting_bp
app.register_blueprint(backtesting_bp)
app.register_blueprint(api_bp)
app.register_blueprint(markets_bp)
app.register_blueprint(events_bp)
app.register_blueprint(auth_bp)
app.register_blueprint(future_orders_bp)
app.register_blueprint(bots_bp)
app.register_blueprint(favorite_traders_bp)
app.register_blueprint(model_replay_bp)
app.register_blueprint(perf_bp)
app.register_blueprint(probes_bp)
app.register_blueprint(scorecard_bp)
app.register_blueprint(bot_analysis_bp)
app.register_blueprint(bot_trades_bp)

@app.route("/health")
def health_check():
    return jsonify({"status": "ok"}), 200

# Serve built React frontend in production
_static_folder = os.path.join(_project_root, "dist", "public")

@app.route("/", defaults={"path": ""})
@app.route("/<path:path>")
def serve_frontend(path):
    if not os.path.isdir(_static_folder):
        return jsonify({"error": "Frontend not built"}), 503
    target = os.path.join(_static_folder, path)
    if path and os.path.isfile(target):
        return send_from_directory(_static_folder, path)
    return send_file(os.path.join(_static_folder, "index.html"))

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5001, debug=False, use_reloader=False)
