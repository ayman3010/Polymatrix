"""Scorecard tab of the Bots page: what each live bot made per US Eastern day, checked against the wallet."""

import logging
import time

from flask import Blueprint, jsonify, request
from _middleware.auth_middleware import require_auth
from _core.database_service import database_service
from _services.scorecard_service import ScorecardService

scorecard_bp = Blueprint("scorecard", __name__, url_prefix="/api")
logger = logging.getLogger(__name__)
service = ScorecardService(database_service)


@scorecard_bp.route("/scorecard", methods=["GET"])
@require_auth
def get_scorecard():
    try:
        days = max(1, min(int(request.args.get("days", 7)), 31))
        return jsonify(service.view(time.time(), days))
    except Exception as e:
        logger.exception("scorecard")
        return jsonify({"error": str(e)}), 500
