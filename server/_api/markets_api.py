"""API route handlers for market endpoints."""

import logging

from flask import Blueprint, jsonify, request
from _clients.pmdata_service import pmdata_service
from _core.service_container import container
from typing import Dict, Any, Optional

logger = logging.getLogger(__name__)

markets_bp = Blueprint("markets", __name__, url_prefix="/api/markets")

@markets_bp.route("/history", methods=["GET"])
def crypto_history():
    """Coins, frames, and days with an archived L2 book."""
    try:
        return jsonify(pmdata_service.history_catalog())
    except Exception as exc:
        logger.exception("crypto history catalog failed")
        return jsonify({"error": str(exc)}), 500


@markets_bp.route("/history/markets", methods=["GET"])
def crypto_history_markets():
    """Slugs for one coin, frame, and UTC day."""
    try:
        slugs = pmdata_service.history_markets(
            request.args.get("coin") or "",
            request.args.get("frame") or "",
            request.args.get("day") or "",
        )
    except ValueError:
        return jsonify({"error": "bad query"}), 400
    except Exception as exc:
        logger.exception("crypto history markets failed")
        return jsonify({"error": str(exc)}), 500
    return jsonify({"slugs": slugs})


@markets_bp.route("/history/chart", methods=["GET"])
def crypto_history_chart():
    """Book, Chainlink, and Binance series for one archived window."""
    slug = (request.args.get("slug") or "").strip()
    try:
        return jsonify(pmdata_service.history_chart(slug))
    except ValueError:
        return jsonify({"error": "bad slug"}), 400
    except LookupError:
        return jsonify({"error": "No data for this window yet"}), 404
    except Exception as exc:
        logger.exception("crypto history chart failed")
        return jsonify({"error": str(exc)}), 500



@markets_bp.route("/<slug>/book", methods=["GET"])
def get_market_order_book(slug):
    """Get order book for a specific market token, returning separate yes/no books."""
    try:
        tokens = container.market_service.get_tokens_from_market(slug)
        if not tokens or len(tokens) < 2:
            return jsonify({"error": "Invalid market tokens returned"}), 400

        yes_token = tokens[0]
        no_token = tokens[1]

        yes_order_book = container.polymarket_api.get_order_book(token_id=yes_token)
        no_order_book = container.polymarket_api.get_order_book(token_id=no_token)

        return jsonify({
            "yes_order_book": yes_order_book,
            "no_order_book": no_order_book
        })
    except ValueError as e:
        if "Market not found or expired" in str(e):
            return jsonify({"error": "Market not found or expired"}), 404
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch order book"}), 500

        
@markets_bp.route("/<market_id>/prices-history", methods=["GET"])
def get_market_prices_history(market_id):
    """Get price history for a specific market token."""
    try:
        start_ts = request.args.get("start_ts")
        end_ts = request.args.get("end_ts")
        interval = request.args.get("interval", "max")
        fidelity = request.args.get("fidelity", 1)

        tokens = container.market_service.get_tokens_from_market(market_id)
        if not tokens or len(tokens) < 2:
            return jsonify({"error": "Invalid market tokens returned"}), 400

        yes_token, no_token = tokens[0], tokens[1]



        ph_yes_response = container.polymarket_api.get_price_history(
            yes_token,
            start_ts=int(start_ts) if start_ts else None,
            end_ts=int(end_ts) if end_ts else None,
            interval=interval,
            fidelity=fidelity,
        )
        ph_no_response = container.polymarket_api.get_price_history(
            no_token,
            start_ts=int(start_ts) if start_ts else None,
            end_ts=int(end_ts) if end_ts else None,
            interval=interval,
            fidelity=fidelity,
        )

        # Extract history array if wrapped in object, otherwise use directly
        ph_yes = ph_yes_response.get("history", []) if isinstance(ph_yes_response, dict) and "history" in ph_yes_response else (ph_yes_response if isinstance(ph_yes_response, list) else [])
        ph_no = ph_no_response.get("history", []) if isinstance(ph_no_response, dict) and "history" in ph_no_response else (ph_no_response if isinstance(ph_no_response, list) else [])

        return jsonify({"yes_price_history": ph_yes, "no_price_history": ph_no})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch price history"}), 500


@markets_bp.route("/<market_id>/price", methods=["GET"])
def get_market_price(market_id):
    """Get price for a specific market token."""
    try:
        side = request.args.get("side")
        # Normalize side to expected CLOB format (e.g. 'BUY' or 'SELL')
        if side:
            try:
                side = side.upper()
            except Exception:
                pass
        tokens = container.market_service.get_tokens_from_market(market_id)
        if not tokens or len(tokens) < 2:
            return jsonify({"error": "Invalid market tokens returned"}), 400

        yes_token, no_token = tokens[0], tokens[1]

        yes_price_response = container.polymarket_api.get_price(yes_token, side=side)
        no_price_response = container.polymarket_api.get_price(no_token, side=side)

        # Extract price values and convert to float
        yes_price_val = float(yes_price_response.get("price", 0)) if isinstance(yes_price_response, dict) else float(yes_price_response or 0)
        no_price_val = float(no_price_response.get("price", 0)) if isinstance(no_price_response, dict) else float(no_price_response or 0)

        return jsonify({
            "yes_price": {"price": yes_price_val},
            "no_price": {"price": no_price_val}
        })
    except ValueError as e:
        if "Market not found or expired" in str(e):
            return jsonify({"error": "Market not found or expired"}), 404
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch price"}), 500


@markets_bp.route("/<market_id>/midpoint", methods=["GET"])
def get_market_midpoint(market_id):
    """Get midpoint price for a specific market token."""
    try:
        tokens = container.market_service.get_tokens_from_market(market_id)
        if not tokens or len(tokens) < 2:
            return jsonify({"error": "Invalid market tokens returned"}), 400

        yes_token, no_token = tokens[0], tokens[1]

        mid_yes = container.polymarket_api.get_midpoint(yes_token)
        mid_no = container.polymarket_api.get_midpoint(no_token)

        return jsonify({"yes_midpoint": mid_yes, "no_midpoint": mid_no})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch trades"}), 500


# NOTE: /trades endpoint removed — trades are no longer exposed by the API.


@markets_bp.route("/<market_id>/orders", methods=["GET"])
def get_market_orders(market_id):
    """Get active orders for a specific market."""
    try:
        limit = int(request.args.get("limit", 100))
        orders = container.polymarket_api.get_orders(market=market_id, limit=limit)
        return jsonify(orders)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch orders"}), 500


@markets_bp.route("/prices", methods=["GET"])
def get_multiple_prices():
    """Get prices for multiple market tokens."""
    try:
        token_ids = request.args.get("token_ids", "").split(",")
        token_ids = [tid.strip() for tid in token_ids if tid.strip()]
        
        if not token_ids:
            return jsonify({"error": "token_ids parameter is required"}), 400
        
        side = request.args.get("side")
        prices = container.polymarket_api.get_prices(token_ids, side=side)
        return jsonify(prices)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch prices"}), 500


@markets_bp.route("/midprices", methods=["GET"])
def get_multiple_midprices():
    """Get midpoint prices for multiple market tokens."""
    try:
        token_ids = request.args.get("token_ids", "").split(",")
        token_ids = [tid.strip() for tid in token_ids if tid.strip()]
        
        if not token_ids:
            return jsonify({"error": "token_ids parameter is required"}), 400
        
        midprices = container.polymarket_api.get_midprices(token_ids)
        return jsonify(midprices)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch midprices"}), 500


@markets_bp.route("/search", methods=["GET"])
def search_markets():
    """Search for markets using the market service."""
    try:
        next_cursor = request.args.get("next_cursor")
        markets = container.polymarket_api.get_markets(next_cursor=next_cursor)
        return jsonify(markets)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to search markets"}), 500


@markets_bp.route("/order/<order_hash>", methods=["GET"])
def get_order(order_hash):
    """Get a specific order by hash."""
    try:
        order = container.polymarket_api.get_order(order_hash)
        return jsonify(order)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch order"}), 500


@markets_bp.route("/<market_id>/holders", methods=["GET"])
def get_market_holders(market_id):
    """Get top holders for YES and NO outcomes for a market."""
    try:
        market_details = container.polymarket_api.get_market_by_slug(market_slug=market_id)
        market_condition_id = market_details.get("conditionId")
        if not market_condition_id:
            return jsonify({"error": "Market condition ID not found"}), 400

        tokens = container.market_service.get_tokens_from_market(market_id)
        if not tokens or len(tokens) < 2:
            return jsonify({"error": "Invalid market tokens returned"}), 400

        yes_token_id, no_token_id = tokens[0], tokens[1]

        limit = int(request.args.get("limit", 100))
        min_balance = request.args.get("minBalance", "1")

        holder_groups = container.polymarket_api.get_holders(
            market_id=market_condition_id,
            limit=limit,
            min_balance=min_balance,
        )

        yes_holders = []
        no_holders = []
        for group in holder_groups:
            token_id = str(group.get("token") or "")
            holders = group.get("holders") or []
            if token_id == yes_token_id:
                yes_holders = holders
            elif token_id == no_token_id:
                no_holders = holders

        yes_top_holder = yes_holders[0] if yes_holders else None
        no_top_holder = no_holders[0] if no_holders else None

        return jsonify({
            "condition_id": market_condition_id,
            "yes_token_id": yes_token_id,
            "no_token_id": no_token_id,
            "yes_holders": yes_holders,
            "no_holders": no_holders,
            "yes_top_holder": yes_top_holder,
            "no_top_holder": no_top_holder
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch holders"}), 500
