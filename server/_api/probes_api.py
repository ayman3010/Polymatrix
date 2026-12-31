"""Probes tab of the Bots page: the standalone live probes on the box and their paper twins (read only)."""

import logging

from flask import Blueprint, jsonify, request
from _middleware.auth_middleware import require_auth
from _core.database_service import database_service
from _services.probes_service import ProbesService

probes_bp = Blueprint("probes", __name__, url_prefix="/api")
logger = logging.getLogger(__name__)
service = ProbesService(database_service)


@probes_bp.route("/probes", methods=["GET"])
@require_auth
def get_probes():
    try:
        return jsonify({"probes": service.probes()})
    except Exception as e:
        logger.exception("probes")
        return jsonify({"error": str(e)}), 500


@probes_bp.route("/probes/<name>/orders", methods=["GET"])
@require_auth
def get_probe_orders(name):
    mode = request.args.get("mode", "live")
    try:
        return jsonify({"orders": service.orders(name, mode)})
    except Exception as e:
        logger.exception("probe orders")
        return jsonify({"error": str(e)}), 500


@probes_bp.route("/probes/<name>/pnl", methods=["GET"])
@require_auth
def get_probe_pnl(name):
    try:
        return jsonify({"series": service.pnl(name)})
    except Exception as e:
        logger.exception("probe pnl")
        return jsonify({"error": str(e)}), 500
