"""Per-user favorite traders."""

import re

from flask import Blueprint, jsonify, request
from _middleware.auth_middleware import require_auth, get_current_user
from _core.database_service import database_service

favorite_traders_bp = Blueprint("favorite_traders", __name__, url_prefix="/api/favorite-traders")

_WALLET_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _list(user_id):
    rows = database_service.execute_query(
        "SELECT wallet_address, name, avatar FROM favorite_traders "
        "WHERE user_id = %s ORDER BY created_at",
        (user_id,),
        fetch_all=True,
    )
    return [{"wallet": r["wallet_address"], "name": r["name"], "avatar": r["avatar"]} for r in rows]


@favorite_traders_bp.route("", methods=["GET"])
@require_auth
def list_favorites():
    return jsonify({"favorites": _list(get_current_user()["id"])}), 200


@favorite_traders_bp.route("/<wallet>", methods=["PUT"])
@require_auth
def add_favorite(wallet):
    if not _WALLET_RE.match(wallet):
        return jsonify({"error": "Invalid wallet address"}), 400
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or wallet)[:255]
    database_service.execute_query(
        "INSERT INTO favorite_traders (user_id, wallet_address, name, avatar) "
        "VALUES (%s, %s, %s, %s) "
        "ON CONFLICT (user_id, wallet_address) DO UPDATE SET name = EXCLUDED.name, avatar = EXCLUDED.avatar",
        (get_current_user()["id"], wallet.lower(), name, body.get("avatar")),
    )
    return jsonify({"favorites": _list(get_current_user()["id"])}), 200


@favorite_traders_bp.route("/<wallet>", methods=["DELETE"])
@require_auth
def remove_favorite(wallet):
    database_service.execute_query(
        "DELETE FROM favorite_traders WHERE user_id = %s AND wallet_address = %s",
        (get_current_user()["id"], wallet.lower()),
    )
    return jsonify({"favorites": _list(get_current_user()["id"])}), 200
