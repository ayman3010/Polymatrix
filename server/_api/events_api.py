"""API route handlers for event endpoints."""

from flask import Blueprint, jsonify, request
from _core.service_container import container

events_bp = Blueprint("events", __name__, url_prefix="/api/events")


@events_bp.route("/search", methods=["GET"])
def public_search():
    """Perform a public search across events, markets, tags, and profiles.
    
    Query params:
      - q: Search query (required)
      - page: Pagination index (default: 1)
      - limit_per_type: Max results per type (default: 10)
      - events_status: Filter events by status (default: "active")
      - search_tags: Include tags (default: true)
      - search_profiles: Include profiles (default: true)
      - keep_closed_markets: Include closed markets (default: 0)
    """
    try:
        query = request.args.get("q", "").strip()
        if not query:
            return jsonify({"error": "Query parameter 'q' is required"}), 400
        
        page = int(request.args.get("page", 1))
        limit_per_type = int(request.args.get("limit_per_type", 10))
        events_status = request.args.get("events_status", "active")
        search_tags = request.args.get("search_tags", "true").lower() == "true"
        search_profiles = request.args.get("search_profiles", "true").lower() == "true"
        keep_closed_markets = int(request.args.get("keep_closed_markets", 0))
        
        results = container.polymarket_api.public_search(
            query=query,
            page=page,
            limit_per_type=limit_per_type,
            events_status=events_status,
            search_tags=search_tags,
            search_profiles=search_profiles,
            keep_closed_markets=keep_closed_markets
        )
        
        return jsonify(results)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": f"Failed to perform search: {str(e)}"}), 500


@events_bp.route("/fetch", methods=["GET"])
def fetch_events():
    """Fetch events using Polymarket API and return a trimmed list.

    Query params:
      - q: optional search query to pass to public search
    """
    try:
        q = request.args.get("q", "")

        events = []
        if q:
            events = container.polymarket_api.get_events_by_keyword(query=q)
        else:
            # If no query provided, allow EventService to run (relies on configured keywords)
            events = container.event_service.fetch_events()

        return jsonify(events)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch events"}), 500


@events_bp.route("/<slug>/event", methods=["GET"])
def get_event_details(slug: str):
    """Get detailed information about a specific event by slug."""
    try:
        event_details = container.polymarket_api.get_event_by_slug(
            event_slug=slug)
        return jsonify(event_details)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch event details"}), 500


@events_bp.route("/<slug>/predictions", methods=["GET"])
def get_event_predictions(slug: str):
    """Get Black-Scholes predictions for markets under a specific event."""
    try:
        bs_predictions = container.event_service.get_bs_predictions(
            event_slug=slug)
        return jsonify(bs_predictions)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch event predictions"}), 500


@events_bp.route("/trump",
                 methods=["GET"
                          ])  # GET /api/events/trump?limit=10&days_prior=3
def get_trump_feed():
    """Return latest Trump Truth Social posts, including image/video media."""
    try:
        limit = int(request.args.get("limit", 100))
        days_prior = int(request.args.get("days_prior", 3))

        # Check if we need a refresh based on time, but don't block heavily
        # if we already have some data.
        from datetime import datetime, timedelta, timezone
        current_time = datetime.now(timezone.utc)
        
        last_update = getattr(container.trump_service, "last_update", None)
        has_data = len(getattr(container.trump_service, "posts", [])) > 0
        
        # If it's been more than 10 mins or we have no data, try a fetch
        if not last_update or (current_time - last_update).total_seconds() > 600 or not has_data:
            try:
                container.trump_service.fetch_posts()
            except Exception as e:
                pass

        cutoff_date = current_time - timedelta(days=days_prior)

        all_posts = getattr(container.trump_service, "posts", [])
        all_posts.sort(key=lambda x: x.get('timestamp', ''), reverse=True)

        filtered_posts = []
        for p in all_posts:
            try:
                p_timestamp = p.get('timestamp')
                if not p_timestamp:
                    continue
                # Handle potential format differences
                try:
                    p_date = datetime.fromisoformat(
                        p_timestamp.replace('Z', '+00:00'))
                except ValueError:
                    # Fallback for other potential formats
                    from email.utils import parsedate_to_datetime
                    p_date = parsedate_to_datetime(p_timestamp)

                if p_date.tzinfo is None:
                    p_date = p_date.replace(tzinfo=timezone.utc)

                if p_date >= cutoff_date:
                    filtered_posts.append(p)
            except Exception:
                continue

        if not filtered_posts and all_posts:
            filtered_posts = all_posts[:limit]

        return jsonify(filtered_posts[:limit])
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch trump feed"}), 500


@events_bp.route("/fedwatch", methods=["GET"])
def get_fedwatch_data():
    """Get CME FedWatch Tool target rate probabilities."""
    try:
        fedwatch_data = container.fedwatch_service.get_fedwatch_data()
        if fedwatch_data is None:
            return jsonify({"error": "Failed to fetch FedWatch data"}), 500
        return jsonify(fedwatch_data)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch FedWatch data"}), 500


@events_bp.route("/macro", methods=["GET"])
def get_macro_dashboard():
    """Get live macro indicators used in Fed rate decisions."""
    try:
        return jsonify(container.macro_service.get_macro_dashboard())
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch macro dashboard", "message": str(e)}), 500


@events_bp.route("/fed/outlook", methods=["GET"])
def get_fed_outlook():
    """Next FOMC meetings, rate expectations and upcoming data releases."""
    try:
        return jsonify(container.fed_service.get_outlook())
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch Fed outlook", "message": str(e)}), 500


@events_bp.route("/fed/news", methods=["GET"])
def get_fed_news():
    """Federal Reserve press releases and speeches, plus recent Fed news headlines."""
    try:
        return jsonify(container.fed_service.get_news())
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch Fed news", "message": str(e)}), 500
