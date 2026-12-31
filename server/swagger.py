"""Swagger/OpenAPI documentation configuration."""

from flask import jsonify
from flask_swagger_ui import get_swaggerui_blueprint

SWAGGER_URL = '/api/docs'
API_URL = '/api/swagger.json'


def get_swagger_blueprint():
    """Create and return the Swagger UI blueprint."""
    return get_swaggerui_blueprint(
        SWAGGER_URL,
        API_URL,
        config={
            'app_name': "PolyMarket Trader Platform API"
        }
    )


def get_swagger_spec():
    """Return the Swagger/OpenAPI specification JSON."""
    return jsonify({
        "swagger": "2.0",
        "info": {
            "title": "PolyMarket Trader Platform API",
            "description": "API for Polymarket-like prediction market interface",
            "version": "1.0.0"
        },
        "basePath": "/",
        "schemes": ["http", "https"],
        "paths": {
            "/api/traders/{trader_id}": {
                "get": {
                    "tags": ["Traders"],
                    "summary": "Get trader profile information",
                    "parameters": [
                        {"name": "trader_id", "in": "path", "type": "string", "required": True}
                    ],
                    "responses": {"200": {"description": "Trader profile data"}}
                }
            },
            "/api/traders/{trader_id}/positions": {
                "get": {
                    "tags": ["Traders"],
                    "summary": "Get trader positions",
                    "parameters": [
                        {"name": "trader_id", "in": "path", "type": "string", "required": True},
                        {"name": "status", "in": "query", "type": "string", "enum": ["active", "closed"]}
                    ],
                    "responses": {"200": {"description": "List of positions"}}
                }
            },
            "/api/traders/{trader_id}/realized-pnl": {
                "get": {
                    "tags": ["Traders"],
                    "summary": "Get trader realized PNL summary",
                    "parameters": [
                        {"name": "trader_id", "in": "path", "type": "string", "required": True},
                        {"name": "limit", "in": "query", "type": "integer", "default": 10}
                    ],
                    "responses": {"200": {"description": "Realized PNL summary"}}
                }
            },
            "/api/markets/{slug}/book": {
                "get": {
                    "tags": ["Markets"],
                    "summary": "Get market order book",
                    "parameters": [
                        {"name": "slug", "in": "path", "type": "string", "required": True}
                    ],
                    "responses": {"200": {"description": "Yes/No order books"}}
                }
            },
            "/api/markets/{market_id}/prices-history": {
                "get": {
                    "tags": ["Markets"],
                    "summary": "Get market price history",
                    "parameters": [
                        {"name": "market_id", "in": "path", "type": "string", "required": True},
                        {"name": "start_ts", "in": "query", "type": "integer"},
                        {"name": "end_ts", "in": "query", "type": "integer"},
                        {"name": "interval", "in": "query", "type": "string", "default": "max"},
                        {"name": "fidelity", "in": "query", "type": "integer", "default": 1}
                    ],
                    "responses": {"200": {"description": "Price history data"}}
                }
            },
            "/api/markets/{market_id}/price": {
                "get": {
                    "tags": ["Markets"],
                    "summary": "Get market current price",
                    "parameters": [
                        {"name": "market_id", "in": "path", "type": "string", "required": True},
                        {"name": "side", "in": "query", "type": "string", "enum": ["BUY", "SELL"]}
                    ],
                    "responses": {"200": {"description": "Current prices"}}
                }
            },
            "/api/markets/{market_id}/midpoint": {
                "get": {
                    "tags": ["Markets"],
                    "summary": "Get market midpoint price",
                    "parameters": [
                        {"name": "market_id", "in": "path", "type": "string", "required": True}
                    ],
                    "responses": {"200": {"description": "Midpoint prices"}}
                }
            },
            "/api/markets/{market_id}/orders": {
                "get": {
                    "tags": ["Markets"],
                    "summary": "Get market active orders",
                    "parameters": [
                        {"name": "market_id", "in": "path", "type": "string", "required": True},
                        {"name": "limit", "in": "query", "type": "integer", "default": 100}
                    ],
                    "responses": {"200": {"description": "Active orders list"}}
                }
            },
            "/api/markets/prices": {
                "get": {
                    "tags": ["Markets"],
                    "summary": "Get prices for multiple tokens",
                    "parameters": [
                        {"name": "token_ids", "in": "query", "type": "string", "required": True, "description": "Comma-separated token IDs"},
                        {"name": "side", "in": "query", "type": "string", "enum": ["BUY", "SELL"]}
                    ],
                    "responses": {"200": {"description": "Price map"}}
                }
            },
            "/api/markets/midprices": {
                "get": {
                    "tags": ["Markets"],
                    "summary": "Get midpoint prices for multiple tokens",
                    "parameters": [
                        {"name": "token_ids", "in": "query", "type": "string", "required": True, "description": "Comma-separated token IDs"}
                    ],
                    "responses": {"200": {"description": "Midprice map"}}
                }
            },
            "/api/markets/order/{order_hash}": {
                "get": {
                    "tags": ["Markets"],
                    "summary": "Get specific order by hash",
                    "parameters": [
                        {"name": "order_hash", "in": "path", "type": "string", "required": True}
                    ],
                    "responses": {"200": {"description": "Order details"}}
                }
            },
            "/api/markets/{market_id}/holders": {
                "get": {
                    "tags": ["Markets"],
                    "summary": "Get market top holders",
                    "parameters": [
                        {"name": "market_id", "in": "path", "type": "string", "required": True},
                        {"name": "limit", "in": "query", "type": "integer", "default": 100},
                        {"name": "minBalance", "in": "query", "type": "string", "default": "1"}
                    ],
                    "responses": {"200": {"description": "Top holders list"}}
                }
            },
            "/api/markets/search": {
                "get": {
                    "tags": ["Markets"],
                    "summary": "Search/list markets",
                    "parameters": [
                        {"name": "next_cursor", "in": "query", "type": "string"}
                    ],
                    "responses": {"200": {"description": "List of markets"}}
                }
            },
            "/api/events/fetch": {
                "get": {
                    "tags": ["Events"],
                    "summary": "Fetch and filter events",
                    "parameters": [
                        {"name": "q", "in": "query", "type": "string"}
                    ],
                    "responses": {"200": {"description": "List of events"}}
                }
            },
            "/api/events/{slug}/event": {
                "get": {
                    "tags": ["Events"],
                    "summary": "Get event details by slug",
                    "parameters": [
                        {"name": "slug", "in": "path", "type": "string", "required": True}
                    ],
                    "responses": {"200": {"description": "Detailed event info"}}
                }
            },
            "/api/events/{slug}/predictions": {
                "get": {
                    "tags": ["Events"],
                    "summary": "Get AI predictions for event markets",
                    "parameters": [
                        {"name": "slug", "in": "path", "type": "string", "required": True}
                    ],
                    "responses": {"200": {"description": "Black-Scholes predictions"}}
                }
            },
            "/api/events/trump": {
                "get": {
                    "tags": ["Events"],
                    "summary": "Get Trump TruthSocial feed",
                    "parameters": [
                        {"name": "limit", "in": "query", "type": "integer", "default": 10},
                        {"name": "days_prior", "in": "query", "type": "integer", "default": 3}
                    ],
                    "responses": {"200": {"description": "TruthSocial posts"}}
                }
            },
            "/api/health": {
                "get": {
                    "tags": ["System"],
                    "summary": "Service health check",
                    "responses": {"200": {"description": "Healthy status"}}
                }
            }
        }
    })
