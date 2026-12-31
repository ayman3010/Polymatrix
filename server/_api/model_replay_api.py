"""Model replay endpoints: ten-second taker classifier outputs over one market's quotes."""

import logging

from flask import Blueprint, jsonify, request

from _services.model_replay_service import model_replay_service

logger = logging.getLogger(__name__)
model_replay_bp = Blueprint("model_replay", __name__, url_prefix="/api/model-replay")


@model_replay_bp.route("/markets", methods=["GET"])
def list_model_replay_markets():
    split = request.args.get("split", "walk")
    try:
        return jsonify(model_replay_service.markets(split))
    except (ValueError, LookupError) as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception:
        logger.exception("Failed to list model replay markets")
        return jsonify({"error": "Failed to list markets"}), 500


@model_replay_bp.route("/market", methods=["GET"])
def get_model_replay_market():
    split = request.args.get("split", "walk")
    slug = (request.args.get("slug") or "").strip()
    if not slug:
        return jsonify({"error": "Missing slug"}), 400
    try:
        return jsonify(model_replay_service.market(split, slug))
    except (ValueError, LookupError) as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception:
        logger.exception("Failed to load model replay for %s", slug)
        return jsonify({"error": "Failed to load market"}), 500
