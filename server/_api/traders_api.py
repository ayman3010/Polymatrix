"""API route handlers for trader and position endpoints."""

import csv
import io
from flask import Blueprint, Response, jsonify, request
from _core.service_container import container

# Create Blueprint for API routes
api_bp = Blueprint("api", __name__, url_prefix="/api")


@api_bp.route("/traders/leaderboard", methods=["GET"])
def get_trader_leaderboard():
    """Get top traders by PnL or volume for a time period."""
    try:
        limit = int(request.args.get("limit", "50"))
        offset = int(request.args.get("offset", "0"))
    except ValueError:
        return jsonify({"error": "Invalid pagination"}), 400
    try:
        return jsonify(container.trader_service.get_leaderboard(
            time_period=request.args.get("period", "DAY"),
            order_by=request.args.get("orderBy", "PNL"),
            category=request.args.get("category", "OVERALL"),
            limit=limit,
            offset=offset,
        ))
    except ValueError:
        return jsonify({"error": "Invalid leaderboard parameters"}), 400
    except Exception:
        return jsonify({"error": "Failed to fetch leaderboard"}), 502


@api_bp.route("/traders/net-pnl", methods=["GET"])
def get_traders_net_pnl():
    """All-time trading PnL after fees for a list of wallets (?wallets=a,b,c)."""
    wallets = [w.strip() for w in request.args.get("wallets", "").split(",") if w.strip()]
    try:
        return jsonify(container.trader_service.get_net_trading_pnl(wallets))
    except Exception:
        return jsonify({"error": "Failed to fetch net PnL"}), 502


@api_bp.route("/traders/updown-leaders", methods=["GET"])
def get_updown_leaders():
    """Wallets ranked on crypto Up/Down results only; scans in the background and reports progress."""
    try:
        min_markets = int(request.args.get("minMarkets", "1"))
        min_per_day = float(request.args.get("minPerDay", "0"))
        limit = int(request.args.get("limit", "100"))
    except ValueError:
        return jsonify({"error": "Invalid paging"}), 400
    try:
        return jsonify(container.updown_leaders_service.get_leaders(
            window=request.args.get("window", "7d"),
            frame=request.args.get("frame", "all"),
            min_markets=min_markets,
            min_per_day=min_per_day,
            sort=request.args.get("sort", "pnl"),
            limit=limit,
            refresh=request.args.get("refresh") == "1",
        ))
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    except Exception:
        return jsonify({"error": "Failed to fetch Up/Down leaders"}), 502


@api_bp.route("/traders/<trader_id>", methods=["GET"])
def get_trader(trader_id):
    """Get trader profile information."""
    try:
        trader = container.trader_service.get_trader_data(trader_id)
        if not trader:
            return jsonify({"error": "Trader not found"}), 404
        return jsonify(trader)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch trader"}), 500


@api_bp.route("/traders/<trader_id>/profile", methods=["GET"])
def get_trader_profile(trader_id):
    try:
        return jsonify(container.trader_service.get_trader_profile(trader_id))
    except Exception:
        return jsonify({"error": "Failed to fetch profile"}), 502


@api_bp.route("/traders/<trader_id>/public-profile", methods=["GET"])
def get_public_profile(trader_id):
    """Polymarket display name and profile image. Does not load positions."""
    try:
        profile = container.trader_service.get_public_profile(trader_id)
    except Exception:
        return jsonify({"error": "Failed to fetch profile"}), 502
    if not profile:
        return jsonify({"error": "Profile not found"}), 404
    return jsonify(profile)


@api_bp.route("/traders/<trader_id>/stats", methods=["GET"])
def get_trader_stats(trader_id):
    try:
        return jsonify(container.trader_service.get_trader_stats_snapshot(trader_id, request.args.get("version")))
    except Exception:
        return jsonify({"error": "Failed to fetch stats"}), 502


@api_bp.route("/traders/<trader_id>/pnl", methods=["GET"])
def get_trader_pnl(trader_id):
    try:
        return jsonify(container.trader_service.get_trader_pnl_chart(
            trader_id, request.args.get("range", "all")))
    except ValueError:
        return jsonify({"error": "Invalid PnL range"}), 400
    except Exception:
        return jsonify({"error": "Failed to fetch PnL"}), 502


@api_bp.route("/traders/<trader_id>/activity-chart", methods=["GET"])
def get_trader_activity_chart(trader_id):
    try:
        return jsonify(container.trader_service.get_trader_activity_chart(trader_id))
    except Exception:
        return jsonify({"error": "Failed to fetch activity chart"}), 502


@api_bp.route("/traders/<trader_id>/performance", methods=["GET"])
def get_trader_performance(trader_id):
    try:
        return jsonify(container.trader_service.get_trader_performance(trader_id))
    except Exception:
        return jsonify({"error": "Failed to fetch trader performance"}), 502


@api_bp.route("/traders/<trader_id>/pnl-breakdown", methods=["GET"])
def get_trader_pnl_breakdown(trader_id):
    try:
        return jsonify(container.trader_service.get_trader_pnl_breakdown(trader_id))
    except Exception:
        return jsonify({"error": "Failed to fetch PnL breakdown"}), 502


@api_bp.route("/traders/<trader_id>/taker-rebate", methods=["GET"])
def get_trader_taker_rebate(trader_id):
    try:
        return jsonify(container.trader_service.get_trader_taker_rebate(trader_id))
    except Exception:
        return jsonify({"error": "Failed to compute taker rebate volume"}), 502


@api_bp.route("/traders/<trader_id>/fingerprint", methods=["GET"])
def get_trader_fingerprint(trader_id):
    try:
        return jsonify(container.trader_service.get_trader_fingerprint(trader_id))
    except Exception:
        return jsonify({"error": "Failed to fetch trader fingerprint"}), 502


@api_bp.route("/traders/<trader_id>/closed-positions", methods=["GET"])
def get_closed_positions_page(trader_id):
    try:
        offset = int(request.args.get("offset", "0"))
    except ValueError:
        return jsonify({"error": "Invalid offset"}), 400
    sort = request.args.get("sort", "date")
    direction = request.args.get("direction", "desc")
    pnl = request.args.get("pnl", "all")
    if offset < 0 or offset > 100000 or offset % 50 or sort not in ("date", "pnl", "slug") or direction not in ("asc", "desc") or pnl not in ("all", "positive", "negative"):
        return jsonify({"error": "Invalid pagination or filter parameters"}), 400
    try:
        return jsonify(container.trader_service.get_closed_positions_page(
            trader_id, offset=offset, search=request.args.get("search", ""), pnl=pnl, sort=sort, direction=direction))
    except Exception:
        return jsonify({"error": "Failed to fetch closed positions"}), 502


@api_bp.route("/traders/<trader_id>/positions", methods=["GET"])
def get_trader_positions(trader_id):
    """Get trader positions (active, closed, or both)."""
    try:
        status = request.args.get("status")
        positions = container.trader_service.get_trader_positions(trader_id, status)
        return jsonify(positions)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch positions"}), 500


@api_bp.route("/traders/<trader_id>/realized-pnl", methods=["GET"])
def get_trader_realized_pnl(trader_id):
    """Get trader realized PNL summary with top positions."""
    try:
        limit = request.args.get("limit", 10, type=int)
        pnl_data = container.trader_service.get_trader_realized_pnl(trader_id, limit)
        return jsonify(pnl_data)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch realized PNL"}), 500


@api_bp.route("/traders/<trader_id>/balance", methods=["GET"])
def get_trader_balance(trader_id):
    """Get USDC balance on Polygon for a wallet address. No auth required."""
    try:
        wallet_address = trader_id.strip()
        if not wallet_address or not wallet_address.startswith("0x"):
            return jsonify({"error": "Valid wallet address (0x...) is required"}), 400
        from _clients.polygonscan_service import polygonscan_service
        balance = polygonscan_service.get_usdc_balance(wallet_address)
        return jsonify({
            "balance": balance,
            "wallet_address": wallet_address,
        }), 200
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to get balance", "message": str(e), "balance": None}), 500


@api_bp.route("/traders/<trader_id>/activity", methods=["GET"])
def get_trader_activity(trader_id):
    """Get trader activity data."""
    try:
        limit = request.args.get("limit", 100, type=int)
        offset = request.args.get("offset", 0, type=int)
        activity_types = request.args.getlist("type")  # Can pass multiple ?type=TRADE&type=SPLIT
        
        activity_data = container.trader_service.get_trader_activity(
            trader_id,
            limit=limit,
            offset=offset,
            activity_types=activity_types if activity_types else None,
        )
        return jsonify(activity_data)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch activity"}), 500


@api_bp.route("/traders/<trader_id>/replay/markets", methods=["GET"])
def search_trader_replay_markets(trader_id):
    try:
        return jsonify(container.trader_service.search_replay_markets(
            trader_id, request.args.get("q", ""), limit=500))
    except Exception:
        return jsonify({"error": "Failed to search markets"}), 502


@api_bp.route("/traders/<trader_id>/replay", methods=["GET"])
def get_trader_market_replay(trader_id):
    slug = (request.args.get("slug") or "").strip()
    if not slug:
        return jsonify({"error": "slug is required"}), 400
    try:
        return jsonify(container.trader_service.get_market_replay(trader_id, slug))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception:
        return jsonify({"error": "Failed to load market replay"}), 502


@api_bp.route("/traders/<trader_id>/replay/book", methods=["GET"])
def get_trader_market_replay_book(trader_id):
    slug = (request.args.get("slug") or "").strip()
    try:
        ts_ms = int(request.args.get("ts") or "0")
    except ValueError:
        return jsonify({"error": "Invalid timestamp"}), 400
    if not slug or ts_ms <= 0:
        return jsonify({"error": "slug and ts are required"}), 400
    try:
        return jsonify(container.trader_service.get_market_replay_book(
            trader_id, slug, ts_ms, request.args.get("outcome", "up")))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception:
        return jsonify({"error": "Failed to load historical book"}), 502


@api_bp.route("/traders/<trader_id>/trades.csv", methods=["GET"])
def download_trader_trades(trader_id):
    """Download a user's public trades as a CSV file."""
    try:
        trades = container.trader_service.get_trader_trades(trader_id)
        fields = [
            "timestamp",
            "side",
            "size",
            "price",
            "notional_usdc",
            "title",
            "slug",
            "outcome",
            "outcomeIndex",
            "conditionId",
            "asset",
            "transactionHash",
            "proxyWallet",
        ]
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for trade in trades:
            try:
                size = float(trade.get("size", 0) or 0)
                price = float(trade.get("price", 0) or 0)
                notional = size * price
            except (TypeError, ValueError):
                notional = ""
            row = dict(trade)
            row["notional_usdc"] = notional
            writer.writerow({field: row.get(field, "") for field in fields})

        response = Response(output.getvalue(), content_type="text/csv; charset=utf-8")
        response.headers["Content-Disposition"] = "attachment; filename=trades.csv"
        return response
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to download trades"}), 500


@api_bp.route("/traders/<trader_id>/transactions", methods=["GET"])
def get_trader_transactions(trader_id):
    """Get recent Polygon USDC transfers for a trader wallet."""
    try:
        limit = request.args.get("limit", 100, type=int)
        transactions = container.trader_service.get_trader_transactions(
            trader_id,
            limit=limit,
        )
        return jsonify(transactions)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch transactions", "message": str(e)}), 500


@api_bp.route("/health", methods=["GET"])
def health_check():
    """Health check endpoint."""
    return jsonify({"status": "healthy"}), 200
