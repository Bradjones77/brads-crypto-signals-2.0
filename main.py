import time
import threading
try:
    import redis
except Exception:
    redis = None

import os
import json
import urllib.request
import urllib.error
import traceback
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional


# ============================================================
# BRAD'S SIGNALS BOT 2.0
# MAIN CONTROLLER
#
# PURPOSE:
#
# Bring together the separate Bot 2.0 engines:
#
# Bitget market data
# Technical analysis
# Market context
# Long-term memory
# Historical pattern matching
# AI analysis
# Confidence calculation
# Signal selection
# Telegram formatting
# Outcome tracking
#
#
# IMPORTANT:
#
# THIS BUILD IS STILL IN DEVELOPMENT MODE.
#
# It does NOT:
#
# - Place trades
# - Modify the existing execution bot
# - Send Telegram messages
# - Start continuous live scanning
# - Require API keys yet
#
# Connections will be added AFTER all files are reviewed.
# ============================================================


BOT_VERSION = "BRADS-SIGNALS-BOT-2.0"

DEVELOPMENT_MODE = True

LIVE_SCANNING_ENABLED = False

TELEGRAM_SENDING_ENABLED = False

AI_CONNECTION_ENABLED = False

DATABASE_CONNECTION_ENABLED = False


# ============================================================
# SIGNAL RULE
# ============================================================


MINIMUM_SIGNAL_CONFIDENCE = 80.0


# ============================================================
# FUTURE SCAN SETTINGS
#
# These will be reviewed before live connection.
# ============================================================


SCAN_INTERVAL_SECONDS = 600

MAX_SIGNALS_PER_BATCH = 5


# ============================================================
# STAGE 8.8 REDIS FOUNDATION
# PostgreSQL remains permanent history. Redis is optional,
# short-lived shared state for health/watchdog data and later locks.
# ============================================================

REDIS_STATE_PREFIX = "signals2:"
REDIS_HEALTH_KEY = REDIS_STATE_PREFIX + "health"
REDIS_WATCHDOG_KEY = REDIS_STATE_PREFIX + "watchdog"
REDIS_SCANNER_LOCK_KEY = REDIS_STATE_PREFIX + "scanner_lock"
REDIS_SCANNER_DONE_PREFIX = REDIS_STATE_PREFIX + "scanner_done:"
REDIS_SCANNER_LOCK_TTL_SECONDS = 240
REDIS_SCANNER_DONE_TTL_SECONDS = 900
REDIS_SIGNAL_SEND_LOCK_PREFIX = REDIS_STATE_PREFIX + "signal_send_lock:"
REDIS_SIGNAL_SENT_PREFIX = REDIS_STATE_PREFIX + "signal_sent:"
REDIS_SIGNAL_SEND_LOCK_TTL_SECONDS = 120
REDIS_SIGNAL_SENT_TTL_SECONDS = 172800

_redis_client = None
_redis_checked = False


def get_redis_client():
    global _redis_client, _redis_checked
    if _redis_checked:
        return _redis_client

    _redis_checked = True
    redis_url = (
        os.environ.get("SIGNALS2_REDIS_URL", "").strip()
        or os.environ.get("REDIS_URL", "").strip()
    )
    if not redis_url:
        print("REDIS STATE: DISABLED (no Redis URL configured)", flush=True)
        return None
    if redis is None:
        print("REDIS STATE: DISABLED (redis package unavailable)", flush=True)
        return None

    try:
        client = redis.Redis.from_url(
            redis_url,
            socket_connect_timeout=3,
            socket_timeout=3,
            decode_responses=True,
        )
        client.ping()
        _redis_client = client
        print("REDIS STATE: READY", flush=True)
        return _redis_client
    except Exception as exc:
        print("REDIS STATE: UNAVAILABLE (" + type(exc).__name__ + ")", flush=True)
        _redis_client = None
        return None


def redis_write_mapping(key, mapping, ttl_seconds):
    client = get_redis_client()
    if client is None:
        return False
    safe_mapping = {
        str(k): ("None" if v is None else str(v))
        for k, v in mapping.items()
    }
    try:
        client.hset(key, mapping=safe_mapping)
        client.expire(key, int(ttl_seconds))
        return True
    except Exception as exc:
        print("REDIS STATE WRITE: FAIL (" + type(exc).__name__ + ")", flush=True)
        return False


def redis_scanner_cycle_done(cycle_token):
    client = get_redis_client()
    if client is None:
        return False
    try:
        return bool(client.exists(REDIS_SCANNER_DONE_PREFIX + str(cycle_token)))
    except Exception as exc:
        print("REDIS SCANNER DONE CHECK: FAIL (" + type(exc).__name__ + ")", flush=True)
        return False


def acquire_scanner_cycle_lock(cycle_token):
    client = get_redis_client()
    if client is None:
        return True
    try:
        return bool(client.set(
            REDIS_SCANNER_LOCK_KEY,
            str(cycle_token),
            nx=True,
            ex=REDIS_SCANNER_LOCK_TTL_SECONDS,
        ))
    except Exception as exc:
        print("REDIS SCANNER LOCK: FAIL OPEN (" + type(exc).__name__ + ")", flush=True)
        return True


def mark_scanner_cycle_done(cycle_token):
    client = get_redis_client()
    if client is None:
        return False
    try:
        client.set(
            REDIS_SCANNER_DONE_PREFIX + str(cycle_token),
            "1",
            ex=REDIS_SCANNER_DONE_TTL_SECONDS,
        )
        return True
    except Exception as exc:
        print("REDIS SCANNER DONE WRITE: FAIL (" + type(exc).__name__ + ")", flush=True)
        return False


def release_scanner_cycle_lock(cycle_token):
    client = get_redis_client()
    if client is None:
        return
    script = """
    if redis.call('get', KEYS[1]) == ARGV[1] then
        return redis.call('del', KEYS[1])
    end
    return 0
    """
    try:
        client.eval(script, 1, REDIS_SCANNER_LOCK_KEY, str(cycle_token))
    except Exception as exc:
        print("REDIS SCANNER UNLOCK: FAIL (" + type(exc).__name__ + ")", flush=True)


# ============================================================
# STAGE 8.6 HEALTH / HEARTBEAT STATE
# Process-local, non-secret health telemetry. A later watchdog/Redis
# stage can persist/share equivalent fields across services.
# ============================================================

_health_lock = threading.Lock()
_health_state = {
    "last_scan": None,
    "last_memory_cycle": None,
    "last_ai_success": None,
    "last_db_write": None,
    "last_telegram_success": None,
    "last_error": None,
    "last_scan_duration_seconds": None,
    "last_memory_duration_seconds": None,
    "outcome_worker_started": None,
    "last_outcome_cycle": None,
    "last_outcome_success": None,
    "last_outcome_duration_seconds": None,
    "last_outcome_error": None,
    "outcome_failures_consecutive": 0,
    "scanner_failures_consecutive": 0,
    "memory_failures_consecutive": 0,
}


def _utc_health_timestamp():
    return datetime.now(timezone.utc).isoformat()


def update_health(**fields):
    with _health_lock:
        for key, value in fields.items():
            if key in _health_state:
                _health_state[key] = value


def print_health_heartbeat(source):
    with _health_lock:
        snapshot = dict(_health_state)
    print(
        "HEALTH HEARTBEAT: source=" + str(source) +
        "; last_scan=" + str(snapshot["last_scan"]) +
        "; last_memory_cycle=" + str(snapshot["last_memory_cycle"]) +
        "; last_ai_success=" + str(snapshot["last_ai_success"]) +
        "; last_db_write=" + str(snapshot["last_db_write"]) +
        "; last_telegram_success=" + str(snapshot["last_telegram_success"]) +
        "; last_scan_duration_seconds=" + str(snapshot["last_scan_duration_seconds"]) +
        "; last_memory_duration_seconds=" + str(snapshot["last_memory_duration_seconds"]) +
        "; outcome_worker_started=" + str(snapshot["outcome_worker_started"]) +
        "; last_outcome_cycle=" + str(snapshot["last_outcome_cycle"]) +
        "; last_outcome_success=" + str(snapshot["last_outcome_success"]) +
        "; last_outcome_duration_seconds=" + str(snapshot["last_outcome_duration_seconds"]) +
        "; last_outcome_error=" + str(snapshot["last_outcome_error"]) +
        "; outcome_failures_consecutive=" + str(snapshot["outcome_failures_consecutive"]) +
        "; last_error=" + str(snapshot["last_error"]),
        flush=True,
    )
    redis_write_mapping(
        REDIS_HEALTH_KEY,
        {"source": source, **snapshot},
        ttl_seconds=7200,
    )


def watchdog_status(source):
    """Process-local Stage 8.7 watchdog foundation.

    This observes health only. It does not restart services, send Telegram
    alerts, change strategy settings, or execute trades.
    """
    with _health_lock:
        snapshot = dict(_health_state)

    issues = []
    now = datetime.now(timezone.utc)

    def age_seconds(value):
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return max(0.0, (now - parsed).total_seconds())
        except Exception:
            return None

    scan_age = age_seconds(snapshot["last_scan"])
    memory_age = age_seconds(snapshot["last_memory_cycle"])
    db_age = age_seconds(snapshot["last_db_write"])

    # Scanner should normally update every five minutes. Allow a generous
    # 12-minute window before flagging it stale.
    if scan_age is not None and scan_age > 720:
        issues.append("scanner_stale")

    # Hourly memory gets a 90-minute window.
    if memory_age is not None and memory_age > 5400:
        issues.append("memory_stale")

    # DB activity is expected during fresh scanner/memory work. Keep the
    # threshold generous to avoid false alarms around duplicate-candle skips.
    if db_age is not None and db_age > 1200:
        issues.append("db_write_stale")

    if int(snapshot["scanner_failures_consecutive"] or 0) >= 3:
        issues.append("scanner_repeated_failures")
    if int(snapshot["memory_failures_consecutive"] or 0) >= 2:
        issues.append("memory_repeated_failures")

    status = "HEALTHY" if not issues else "WARNING"
    print(
        "WATCHDOG STATUS: source=" + str(source) +
        "; status=" + status +
        "; issues=" + (",".join(issues) if issues else "none") +
        "; scan_age_seconds=" + str(None if scan_age is None else round(scan_age, 1)) +
        "; memory_age_seconds=" + str(None if memory_age is None else round(memory_age, 1)) +
        "; db_age_seconds=" + str(None if db_age is None else round(db_age, 1)) +
        "; scanner_failures_consecutive=" +
        str(snapshot["scanner_failures_consecutive"]) +
        "; memory_failures_consecutive=" +
        str(snapshot["memory_failures_consecutive"]),
        flush=True,
    )
    redis_write_mapping(
        REDIS_WATCHDOG_KEY,
        {
            "source": source,
            "status": status,
            "issues": ",".join(issues) if issues else "none",
            "scan_age_seconds": None if scan_age is None else round(scan_age, 1),
            "memory_age_seconds": None if memory_age is None else round(memory_age, 1),
            "db_age_seconds": None if db_age is None else round(db_age, 1),
            "scanner_failures_consecutive": snapshot["scanner_failures_consecutive"],
            "memory_failures_consecutive": snapshot["memory_failures_consecutive"],
        },
        ttl_seconds=7200,
    )
    return {"status": status, "issues": issues}


# ============================================================
# SAFE IMPORTS
#
# During the build stage, some integrations may deliberately
# be unavailable.
#
# main.py should still load so we can test the structure.
# ============================================================


try:

    import technical_analysis

except Exception:

    technical_analysis = None


try:

    import market_context

except Exception:

    market_context = None


try:

    import memory_engine

except Exception:

    memory_engine = None


try:

    import outcome_tracker

except Exception:

    outcome_tracker = None


try:

    import pattern_memory

except Exception:

    pattern_memory = None


try:

    import ai_analyst

except Exception as exc:

    ai_analyst = None
    print(
        "AI ANALYST IMPORT ERROR: " + type(exc).__name__ + ": " + str(exc),
        flush=True,
    )


try:

    import confidence_engine

except Exception:

    confidence_engine = None


try:

    import signal_selector

except Exception:

    signal_selector = None


try:

    import telegram_formatter

except Exception:

    telegram_formatter = None


try:

    import telegram_sender

except Exception:

    telegram_sender = None


try:

    import bitget_market

except Exception:

    bitget_market = None


# ============================================================
# TIME
# ============================================================


def utc_now():

    return datetime.now(
        timezone.utc
    )


def runtime_telegram_sending_enabled():

    return (
        DEVELOPMENT_MODE
        and os.environ.get(
            "SIGNALS2_TELEGRAM_SENDING_ENABLED",
            "",
        ).strip().lower() == "true"
    )


# ============================================================
# MODULE STATUS
# ============================================================


def module_status():

    return {

        "bitget_market":
        bitget_market is not None,

        "technical_analysis":
        technical_analysis is not None,

        "market_context":
        market_context is not None,

        "memory_engine":
        memory_engine is not None,

        "outcome_tracker":
        outcome_tracker is not None,

        "pattern_memory":
        pattern_memory is not None,

        "ai_analyst":
        ai_analyst is not None,

        "confidence_engine":
        confidence_engine is not None,

        "signal_selector":
        signal_selector is not None,

        "telegram_formatter":
        telegram_formatter is not None,
    }


# ============================================================
# BUILD OPPORTUNITY
#
# This is the common structure passed between Bot 2.0 files.
# ============================================================


def build_opportunity(
    symbol: str,
    direction: str,
    current_price: float,
    observed_at=None,
) -> Dict[str, Any]:

    if observed_at is None:

        observed_at = utc_now()

    return {

        "bot_version":
        BOT_VERSION,

        "symbol":
        str(
            symbol
        ).upper(),

        "direction":
        str(
            direction
        ).upper(),

        "current_price":
        float(
            current_price
        ),

        "entry_price":
        float(
            current_price
        ),

        "observed_at":
        observed_at,

        "technical_analysis":
        {},

        "market_context":
        {},

        "memory_analysis":
        {},

        "ai_result":
        {},

        "confidence_result":
        {},

        "selector_result":
        {},

        "telegram_message":
        None,
    }


# ============================================================
# TECHNICAL ANALYSIS STAGE
# ============================================================


def run_technical_stage(
    opportunity: Dict[str, Any],
    multi_timeframe_candles: Dict[str, Any],
) -> Dict[str, Any]:

    if technical_analysis is None:

        opportunity[
            "technical_analysis"
        ] = {}

        return opportunity

    try:

        result = (
            technical_analysis.analyze_symbol(
                symbol=opportunity["symbol"],
                multi_timeframe_candles=multi_timeframe_candles
            )
        )

        opportunity[
            "technical_analysis"
        ] = result or {}

    except Exception as exc:

        opportunity[
            "technical_analysis"
        ] = {

            "error":
            str(
                exc
            )
        }

    return opportunity


# ============================================================
# MARKET CONTEXT STAGE
#
# The complete market-context object can be prepared once per
# scan and then attached to each opportunity.
# ============================================================


def run_market_context_stage(
    opportunity: Dict[str, Any],
    full_market_context: Dict[str, Any],
) -> Dict[str, Any]:

    opportunity[
        "market_context"
    ] = (
        full_market_context
        if isinstance(
            full_market_context,
            dict,
        )
        else {}
    )

    return opportunity


# ============================================================
# HISTORICAL MEMORY STAGE
#
# This remains inactive until the database is connected.
# ============================================================


def run_memory_stage(
    opportunity: Dict[str, Any],
    database_connection=None,
) -> Dict[str, Any]:

    if (
        pattern_memory is None
        or database_connection is None
    ):

        opportunity[
            "memory_analysis"
        ] = {

            "memory_usable":
            False,

            "memory_score":
            None,

            "reason":
            "Historical database not connected yet.",
        }

        return opportunity

    try:

        combined_features = {}
        technical_features = {}
        market_features = {}

        technical = (
            opportunity.get(
                "technical_analysis",
                {}
            )
            or {}
        )

        market = (
            opportunity.get(
                "market_context",
                {}
            )
            or {}
        )

        if technical_analysis is not None:

            try:

                technical_features = (
                    technical_analysis
                    .build_feature_vector(
                        technical
                    )
                )

                if isinstance(
                    technical_features,
                    dict,
                ):

                    combined_features.update(
                        technical_features
                    )

            except Exception:

                pass

        if market_context is not None:

            try:

                market_features = (
                    market_context
                    .build_context_features(
                        market
                    )
                )

                if isinstance(
                    market_features,
                    dict,
                ):

                    combined_features.update(
                        market_features
                    )

            except Exception:

                pass

        result = (
            pattern_memory
            .analyze_pattern_memory(
                conn=database_connection,
                symbol=opportunity[
                    "symbol"
                ],
                direction=opportunity[
                    "direction"
                ],
                technical_features=technical_features if isinstance(technical_features, dict) else {},
                market_features=market_features if isinstance(market_features, dict) else {},
                opportunity_time=opportunity[
                    "observed_at"
                ],
            )
        )

        opportunity[
            "memory_analysis"
        ] = result or {}

    except Exception as exc:

        opportunity[
            "memory_analysis"
        ] = {

            "memory_usable":
            False,

            "memory_score":
            None,

            "error":
            str(
                exc
            ),
        }

    return opportunity


# ============================================================
# CONTROLLED AI SCAN LIMITS
#
# Normal scanning uses cheap technical/market/memory evidence first.
# The scanner ranks all qualifying opportunities and passes only the
# strongest local per-cycle targets to AI. No mutable global AI budget
# state is used, so a failed AI request or scanner cycle cannot leave
# request-budget state stuck for the next cycle.
# This does not change the final 80/100 gate.
# ============================================================

AI_PRE_SCREEN_THRESHOLD = 65.0
AI_MAX_CALLS_PER_SCAN = 3


# ============================================================
# AI STAGE
#
# File 8 deliberately returns unavailable until we connect
# the AI at the final integration stage.
# ============================================================


def run_ai_stage(
    opportunity: Dict[str, Any],
) -> Dict[str, Any]:

    unavailable = {
        "available": False,
        "ai_score": None,
    }

    if ai_analyst is None:
        opportunity["ai_result"] = dict(unavailable)
        return opportunity

    # AI remains opt-in.
    ai_enabled = (
        os.environ.get("SIGNALS2_AI_ENABLED", "")
        .strip().lower() == "true"
    )
    if not ai_enabled:
        opportunity["ai_result"] = dict(unavailable)
        return opportunity

    # Stage 8.4: AI request limiting is owned by the scanner's local
    # ranked target list. run_ai_stage() therefore has no cross-cycle
    # mutable budget state to reset or accidentally leave stuck.

    try:
        result = ai_analyst.analyze_with_ai(
            symbol=opportunity["symbol"],
            direction=opportunity["direction"],
            current_price=opportunity["current_price"],
            technical_analysis=opportunity.get("technical_analysis", {}),
            market_context=opportunity.get("market_context", {}),
            memory_analysis=opportunity.get("memory_analysis", {}),
        )
        opportunity["ai_result"] = result or dict(unavailable)

    except Exception as exc:
        opportunity["ai_result"] = {
            "available": False,
            "ai_score": None,
            "error_type": type(exc).__name__,
        }

    return opportunity


# ============================================================
# CONFIDENCE STAGE
# ============================================================


def run_confidence_stage(
    opportunity: Dict[str, Any],
) -> Dict[str, Any]:

    if confidence_engine is None:

        opportunity[
            "confidence_result"
        ] = {

            "final_confidence":
            0.0,

            "eligible":
            False,

            "decision":
            "REJECTED",

            "rejection_reason":
            "Confidence engine unavailable",
        }

        return opportunity

    try:

        result = (
            confidence_engine
            .calculate_final_confidence(
                symbol=opportunity[
                    "symbol"
                ],
                direction=opportunity[
                    "direction"
                ],
                technical_analysis=opportunity.get(
                    "technical_analysis",
                    {},
                ),
                market_context=opportunity.get(
                    "market_context",
                    {},
                ),
                memory_analysis=opportunity.get(
                    "memory_analysis",
                    {},
                ),
                ai_result=opportunity.get(
                    "ai_result",
                    {},
                ),
            )
        )

        opportunity[
            "confidence_result"
        ] = result or {}

    except Exception as exc:

        opportunity[
            "confidence_result"
        ] = {

            "final_confidence":
            0.0,

            "eligible":
            False,

            "decision":
            "REJECTED",

            "rejection_reason":
            str(
                exc
            ),
        }

    return opportunity


# ============================================================
# ANALYSE ONE OPPORTUNITY
#
# This is the core Bot 2.0 reasoning pipeline.
# ============================================================


def analyse_opportunity(
    symbol: str,
    direction: str,
    current_price: float,
    multi_timeframe_candles: Dict[str, Any],
    full_market_context: Dict[str, Any],
    database_connection=None,
    observed_at=None,
    use_ai: bool = True,
) -> Dict[str, Any]:

    opportunity = (
        build_opportunity(
            symbol=symbol,
            direction=direction,
            current_price=current_price,
            observed_at=observed_at,
        )
    )

    opportunity = (
        run_technical_stage(
            opportunity,
            multi_timeframe_candles,
        )
    )

    opportunity = (
        run_market_context_stage(
            opportunity,
            full_market_context,
        )
    )

    opportunity = (
        run_memory_stage(
            opportunity,
            database_connection,
        )
    )

    if use_ai:
        opportunity = (
            run_ai_stage(
                opportunity
            )
        )
    else:
        opportunity["ai_result"] = {
            "available": False,
            "ai_score": None,
            "reasoning_summary": "AI intentionally disabled for memory observation.",
        }

    opportunity = (
        run_confidence_stage(
            opportunity
        )
    )

    return opportunity


# ============================================================
# SELECT BEST SIGNALS
# ============================================================


def select_best_signals(
    opportunities: List[Dict[str, Any]],
    recent_signal_times=None,
) -> Dict[str, Any]:

    if signal_selector is None:

        return {

            "selected":
            [],

            "rejected":
            opportunities,

            "error":
            "Signal selector unavailable",
        }

    return (
        signal_selector.select_signals(
            opportunities=opportunities,
            recent_signal_times=recent_signal_times,
            max_signals=MAX_SIGNALS_PER_BATCH,
        )
    )


# ============================================================
# FORMAT SELECTED SIGNALS
#
# Still does NOT send anything to Telegram.
# ============================================================


def format_selected_signals(
    selected_opportunities: List[
        Dict[str, Any]
    ],
) -> List[Dict[str, Any]]:

    if telegram_formatter is None:

        return []

    return (
        telegram_formatter
        .format_selected_signals(
            selected_opportunities
        )
    )


# ============================================================
# PROCESS A COMPLETED ANALYSIS BATCH
#
# Input:
# already analysed opportunities
#
# Output:
# selected signals + formatted messages
#
# No Telegram sending occurs.
# ============================================================


def process_analysis_batch(
    opportunities: List[Dict[str, Any]],
    recent_signal_times=None,
) -> Dict[str, Any]:

    selection = (
        select_best_signals(
            opportunities,
            recent_signal_times,
        )
    )

    selected = (
        selection.get(
            "selected",
            []
        )
    )

    formatted = (
        format_selected_signals(
            selected
        )
    )

    return {

        "bot_version":
        BOT_VERSION,

        "processed_at":
        utc_now(),

        "opportunity_count":
        len(
            opportunities
        ),

        "selected_count":
        len(
            selected
        ),

        "selection":
        selection,

        "opportunities":
        opportunities,

        "formatted_signals":
        formatted,
    }


# ============================================================
# FUTURE DATABASE STORAGE
#
# This deliberately does nothing yet.
#
# During final integration this will store EVERY considered
# opportunity:
#
# - signals we send
# - signals below 80
# - signals rejected by evidence gates
# - duplicate/cooldown opportunities
#
# This is essential for unbiased learning.
# ============================================================


def store_analysis_batch(
    batch_result: Dict[str, Any],
    database_connection=None,
):
    """Store all considered opportunities, including selector rejections.

    Does not connect automatically, send messages, or execute trades.
    The caller supplies an explicit database connection. Fail closed on
    malformed records and propagate database errors to the caller.
    """
    if database_connection is None:
        return {"stored": False, "count": 0,
                "reason": "Explicit database connection required."}
    if memory_engine is None or technical_analysis is None or market_context is None:
        raise RuntimeError("Required memory/feature module unavailable")
    if not isinstance(batch_result, dict):
        raise ValueError("Invalid analysis batch")
    opportunities = batch_result.get("opportunities")
    if not isinstance(opportunities, list):
        raise ValueError("Batch must contain the complete opportunities list")
    selection = batch_result.get("selection") or {}
    if not isinstance(selection, dict):
        raise ValueError("Invalid selection result")
    selected = selection.get("selected") or []
    if not isinstance(selected, list):
        raise ValueError("Invalid selected list")
    selected_ids = {id(item) for item in selected}
    if len(selected_ids) != len(selected) or any(
            not any(item is candidate for candidate in opportunities)
            for item in selected):
        raise ValueError("Selected items must belong to the original batch")
    if batch_result.get("opportunity_count") != len(opportunities):
        raise ValueError("Opportunity count mismatch")
    stored_ids = []
    for opportunity in opportunities:
        if not isinstance(opportunity, dict):
            raise ValueError("Malformed opportunity")
        confidence = opportunity.get("confidence_result") or {}
        if not isinstance(confidence, dict):
            raise ValueError("Malformed confidence result")
        score = float(confidence.get("final_confidence"))
        if not __import__("math").isfinite(score) or not 0 <= score <= 100:
            raise ValueError("Invalid confidence score")
        technical = opportunity.get("technical_analysis") or {}
        market = opportunity.get("market_context") or {}
        if not isinstance(technical, dict) or not isinstance(market, dict):
            raise ValueError("Malformed analysis features")
        tech_features = technical_analysis.build_feature_vector(technical)
        market_features = market_context.build_context_features(market)
        if not isinstance(tech_features, dict) or not isinstance(market_features, dict):
            raise ValueError("Feature extraction failed")
        components = confidence.get("component_scores") or {}
        if not isinstance(components, dict):
            raise ValueError("Malformed confidence components")
        is_selected = id(opportunity) in selected_ids
        # Selection is not proof of Telegram delivery. Never mark as sent here.
        decision = "SELECTED_NOT_SENT" if is_selected else "REJECTED"
        reason = None if is_selected else (
            opportunity.get("selector_rejection_reason")
            or confidence.get("rejection_reason")
            or "Not selected by batch selector"
        )
        record_id = memory_engine.store_opportunity(
            conn=database_connection,
            symbol=opportunity["symbol"],
            direction=opportunity["direction"],
            entry_price=opportunity["entry_price"],
            decision=decision,
            technical_features=tech_features,
            market_features=market_features,
            raw_analysis=technical,
            raw_market_context=market,
            final_confidence=score,
            technical_confidence=components.get("technical"),
            memory_confidence=components.get("memory"),
            ai_confidence=components.get("ai"),
            market_confidence=components.get("market"),
            rejection_reason=reason,
            signal_sent=False,
            ai_analysis=opportunity.get("ai_result") or {},
            model_version="SIGNALS2_AI_INTEGRATED_V1",
            strategy_version="SIGNALS2_SCANNER_MEMORY_AI_V1",
            created_at=opportunity["observed_at"],
        )
        stored_ids.append(record_id)
    if len(set(stored_ids)) != len(stored_ids):
        raise ValueError("Duplicate opportunity IDs in batch")
    return {"stored": True, "count": len(stored_ids),
            "opportunity_ids": stored_ids, "signals_sent": 0}


# ============================================================
# FUTURE TELEGRAM SENDER
#
# Deliberately disabled.
# ============================================================


def redis_signal_already_sent(opportunity_id):
    client = get_redis_client()
    if client is None:
        return False
    try:
        return bool(client.exists(REDIS_SIGNAL_SENT_PREFIX + str(opportunity_id)))
    except Exception as exc:
        print("REDIS SIGNAL SENT CHECK: FAIL (" + type(exc).__name__ + ")", flush=True)
        return False


def acquire_signal_send_lock(opportunity_id):
    client = get_redis_client()
    if client is None:
        return True
    try:
        return bool(client.set(
            REDIS_SIGNAL_SEND_LOCK_PREFIX + str(opportunity_id),
            "1",
            nx=True,
            ex=REDIS_SIGNAL_SEND_LOCK_TTL_SECONDS,
        ))
    except Exception as exc:
        print("REDIS SIGNAL SEND LOCK: FAIL CLOSED (" + type(exc).__name__ + ")", flush=True)
        return False


def mark_signal_sent_redis(opportunity_id):
    client = get_redis_client()
    if client is None:
        return False
    try:
        client.set(
            REDIS_SIGNAL_SENT_PREFIX + str(opportunity_id),
            "1",
            ex=REDIS_SIGNAL_SENT_TTL_SECONDS,
        )
        return True
    except Exception as exc:
        print("REDIS SIGNAL SENT WRITE: FAIL (" + type(exc).__name__ + ")", flush=True)
        return False


def release_signal_send_lock(opportunity_id):
    client = get_redis_client()
    if client is None:
        return
    try:
        client.delete(REDIS_SIGNAL_SEND_LOCK_PREFIX + str(opportunity_id))
    except Exception as exc:
        print("REDIS SIGNAL SEND UNLOCK: FAIL (" + type(exc).__name__ + ")", flush=True)


def send_formatted_signals(
    formatted_signals: List[Dict[str, Any]],
    selected_opportunities: Optional[List[Dict[str, Any]]] = None,
    opportunity_ids: Optional[List[str]] = None,
    database_connection=None,
):

    if not runtime_telegram_sending_enabled():
        return {
            "sent": 0,
            "attempted": 0,
            "reason": "Runtime Telegram sending disabled.",
        }

    if not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED:
        raise RuntimeError("Telegram runtime safety flags invalid")

    if telegram_sender is None or telegram_formatter is None:
        raise RuntimeError("Telegram sender or formatter unavailable")

    if database_connection is None:
        raise RuntimeError("Explicit database connection required for Telegram sending")

    if not isinstance(formatted_signals, list):
        raise ValueError("Invalid formatted signal list")
    if not isinstance(selected_opportunities, list):
        raise ValueError("Selected opportunities required")
    if not isinstance(opportunity_ids, list):
        raise ValueError("Opportunity IDs required")
    if len(formatted_signals) != len(selected_opportunities):
        raise ValueError("Formatted/selected signal count mismatch")

    id_by_object = {
        id(opportunity): record_id
        for opportunity, record_id in zip(
            selected_opportunities,
            opportunity_ids,
        )
    }

    sent = 0
    attempted = 0

    for record, opportunity in zip(
        formatted_signals,
        selected_opportunities,
    ):
        if not isinstance(record, dict) or record.get("ready") is not True:
            raise RuntimeError("Formatter produced a non-ready selected signal")

        confidence = opportunity.get("confidence_result") or {}
        score = float(confidence.get("final_confidence", 0))
        if (
            score < MINIMUM_SIGNAL_CONFIDENCE
            or confidence.get("eligible") is not True
            or confidence.get("decision") != "ELIGIBLE"
            or (confidence.get("evidence_gates") or {}).get("passed") is not True
            or opportunity.get("selector_status") != "SELECTED"
        ):
            raise RuntimeError("Telegram candidate violated approval gates")

        record_id = id_by_object.get(id(opportunity))
        if not record_id:
            raise RuntimeError("Missing durable opportunity ID for Telegram signal")

        # Durable duplicate protection: only SELECTED_NOT_SENT + signal_sent=FALSE
        # may proceed. The row was stored before this function is called.
        with database_connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT signal_sent, decision
                FROM signals2_opportunities
                WHERE opportunity_id = %s
                FOR UPDATE
                """,
                (record_id,),
            )
            row = cursor.fetchone()

        if row is None:
            raise RuntimeError("Telegram opportunity row missing")

        already_sent = bool(row[0])
        decision = str(row[1] or "")
        if already_sent or decision == "SENT":
            continue
        if decision != "SELECTED_NOT_SENT":
            raise RuntimeError("Telegram opportunity is not in sendable state")

        # Stage 8.9: Redis is a fast cross-instance send guard. PostgreSQL
        # remains the durable source of truth. If Redis says this exact
        # opportunity was already sent, do not send it again.
        if redis_signal_already_sent(record_id):
            print(
                "TELEGRAM REDIS DEDUP: SKIP opportunity_id=" + str(record_id),
                flush=True,
            )
            continue

        signal_send_lock_acquired = acquire_signal_send_lock(record_id)
        if not signal_send_lock_acquired:
            print(
                "TELEGRAM REDIS SEND LOCK: SKIP opportunity_id=" + str(record_id),
                flush=True,
            )
            continue

        print(
            "TELEGRAM REDIS SEND LOCK: ACQUIRED opportunity_id=" + str(record_id),
            flush=True,
        )

        attempted += 1
        try:
            result = telegram_sender.send_signal_record(record)

            if result.get("sent") is not True:
                # Fail closed. Do not mark sent and do not silently retry here.
                raise RuntimeError(
                    "Telegram delivery failed: " +
                    str(result.get("reason") or "unknown")
                )

            # Telegram confirmed receipt. Set the short-term Redis sent marker
            # before the durable DB update to reduce duplicate-send risk during
            # a process crash/restart in this narrow window.
            mark_signal_sent_redis(record_id)

        except Exception:
            # A failed/unconfirmed send must not leave a live Redis send lock.
            release_signal_send_lock(record_id)
            raise

        # Only confirmed Telegram success changes the durable sent state.
        with database_connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE signals2_opportunities
                SET signal_sent = TRUE,
                    decision = 'SENT'
                WHERE opportunity_id = %s
                  AND signal_sent = FALSE
                  AND decision = 'SELECTED_NOT_SENT'
                """,
                (record_id,),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Telegram sent-state update failed")
        database_connection.commit()
        release_signal_send_lock(record_id)
        print(
            "TELEGRAM REDIS SENT MARKER: SET opportunity_id=" + str(record_id),
            flush=True,
        )
        sent += 1

    return {
        "sent": sent,
        "attempted": attempted,
        "reason": "Telegram runtime delivery completed.",
    }


# ============================================================
# FUTURE OUTCOME TRACKING
#
# The actual outcome tracker already exists.
#
# It will be connected after the database + Bitget data
# integration has been fully checked.
# ============================================================


def run_outcome_tracking(
    database_connection=None,
):

    if database_connection is None:

        return {

            "updated":
            0,

            "reason":
            "Database not connected.",
        }

    if outcome_tracker is None:

        return {

            "updated":
            0,

            "reason":
            "Outcome tracker unavailable.",
        }

    return {

        "updated":
        0,

        "reason":
        "Outcome tracking integration deferred until final review.",
    }


# ============================================================
# DEVELOPMENT STATUS
# ============================================================


def development_status():

    status = module_status()

    loaded = sum(
        1
        for available in status.values()
        if available
    )

    total = len(
        status
    )

    return {

        "bot_version":
        BOT_VERSION,

        "development_mode":
        DEVELOPMENT_MODE,

        "modules_loaded":
        loaded,

        "modules_expected":
        total,

        "modules":
        status,

        "minimum_signal_confidence":
        MINIMUM_SIGNAL_CONFIDENCE,

        "live_scanning":
        LIVE_SCANNING_ENABLED,

        "telegram_sending":
        TELEGRAM_SENDING_ENABLED,

        "ai_connection":
        AI_CONNECTION_ENABLED,

        "database_connection":
        DATABASE_CONNECTION_ENABLED,

        "trade_execution":
        False,
    }


# ============================================================
# PRINT STARTUP STATUS
# ============================================================


def print_startup_status():

    status = (
        development_status()
    )

    print(
        "=" * 60,
        flush=True,
    )

    print(
        BOT_VERSION,
        flush=True,
    )

    print(
        "=" * 60,
        flush=True,
    )

    print(
        "DEVELOPMENT MODE:",
        status[
            "development_mode"
        ],
        flush=True,
    )

    _telegram_runtime_raw = os.environ.get(
        "SIGNALS2_TELEGRAM_SENDING_ENABLED",
        "",
    )
    print(
        "TELEGRAM RUNTIME ENV DETECTED:",
        bool(_telegram_runtime_raw),
        flush=True,
    )
    print(
        "TELEGRAM RUNTIME ENABLED:",
        runtime_telegram_sending_enabled(),
        flush=True,
    )

    print(
        "MODULES LOADED:",
        f"{status['modules_loaded']}/"
        f"{status['modules_expected']}",
        flush=True,
    )

    for module_name, available in (
        status[
            "modules"
        ].items()
    ):

        print(
            f"{module_name}: "
            f"{'READY' if available else 'NOT LOADED'}",
            flush=True,
        )

    print(
        "MINIMUM SIGNAL CONFIDENCE:",
        MINIMUM_SIGNAL_CONFIDENCE,
        flush=True,
    )

    print(
        "0-79.99: DO NOT SEND",
        flush=True,
    )

    print(
        "80-100: ELIGIBLE",
        flush=True,
    )

    print(
        "LIVE SCANNING: DISABLED",
        flush=True,
    )

    print(
        "TELEGRAM SENDING: DISABLED",
        flush=True,
    )

    print(
        "AI API CONNECTION: DEFERRED",
        flush=True,
    )

    print(
        "DATABASE CONNECTION: DEFERRED",
        flush=True,
    )

    print(
        "BITGET KEYS: NOT REQUIRED YET",
        flush=True,
    )

    print(
        "TRADE EXECUTION CODE: NONE",
        flush=True,
    )

    print(
        "=" * 60,
        flush=True,
    )


# ============================================================
# DEVELOPMENT SELF TEST
#
# Running:
#
# python main.py
#
# will ONLY print the development status.
#
# It will NOT scan, send Telegram messages or place trades.
# ============================================================


def development_self_test():

    print_startup_status()

    print(
        "\nBOT 2.0 CONTROLLER STRUCTURE: READY",
        flush=True,
    )

    print(
        "LIVE CONNECTIONS WILL BE ADDED "
        "AFTER FINAL CROSS-FILE REVIEW.",
        flush=True,
    )


# ============================================================
# EXPLICIT TELEGRAM CONNECTION TEST ONLY
# This does not enable market scanning or signal delivery.
# Set SIGNALS2_TELEGRAM_TEST_ON_START=true for ONE deployment,
# then remove/reset it to avoid another message on restart.
# ============================================================


def send_telegram_connection_test():
    token = os.environ.get("SIGNALS2_TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("SIGNALS2_TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("TELEGRAM TEST: missing token or chat ID", flush=True)
        return False
    if not chat_id.lstrip("-").isdigit():
        print("TELEGRAM TEST: invalid chat ID", flush=True)
        return False

    payload = json.dumps({
        "chat_id": chat_id,
        "text": "Signals Bot 2.0: Telegram connection test successful. "
                "This is NOT a trading signal. Live scanning and signal sending remain disabled.",
    }).encode("utf-8")
    request = urllib.request.Request(
        "https://api.telegram.org/bot" + token + "/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            result = json.loads(response.read(65536).decode("utf-8"))
        if result.get("ok") is True:
            print("TELEGRAM TEST: message sent successfully", flush=True)
            return True
        print("TELEGRAM TEST: Telegram rejected the message", flush=True)
    except urllib.error.HTTPError as exc:
        # Do not print response body or URL: URL contains the secret token.
        print("TELEGRAM TEST: HTTP error status", exc.code, flush=True)
    except Exception as exc:
        # Avoid printing exception text, which can contain the token URL.
        print("TELEGRAM TEST: connection failed (" + type(exc).__name__ + ")", flush=True)
    return False


# ============================================================
# MAIN
# ============================================================




# ============================================================
# STEP 3: OPT-IN, ONE-SHOT, READ-ONLY INTEGRATION DIAGNOSTIC
# No database connection, AI API, Telegram network call, or trading.
# ============================================================
def run_read_only_integration_diagnostic():
    prefix = "INTEGRATION DIAGNOSTIC: "
    print(prefix + "START (BTCUSDT/ETHUSDT; no sends or trades)", flush=True)
    required = (bitget_market, technical_analysis, market_context,
                confidence_engine, signal_selector, telegram_formatter)
    if not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED or any(m is None for m in required):
        print(prefix + "FAIL (safety flag or required module)", flush=True)
        return False
    try:
        frames = ("5m", "15m", "30m", "1H", "4H", "1D")
        analyses, candle_sets, prices = {}, {}, {}
        for symbol in ("BTCUSDT", "ETHUSDT"):
            candles = bitget_market.get_multi_timeframe_candles(
                symbol=symbol, timeframes=frames, limit=200)
            counts = {frame: len(candles.get(frame, [])) for frame in frames}
            print(prefix + symbol + " candle counts " + str(counts), flush=True)
            if any(n < 55 for n in counts.values()):
                raise ValueError(symbol + " insufficient closed candle history")
            analysis = technical_analysis.analyze_symbol(
                symbol=symbol, multi_timeframe_candles=candles)
            if not all(analysis.get("timeframes", {}).get(frame, {}).get("valid") for frame in frames):
                raise ValueError(symbol + " invalid technical timeframe")
            last = candles["5m"][-1]
            price = float(last["close"])
            if price <= 0:
                raise ValueError(symbol + " invalid last closed price")
            analyses[symbol], candle_sets[symbol], prices[symbol] = analysis, candles, price
        full_context = market_context.build_market_context(
            btc_analysis=analyses["BTCUSDT"], eth_analysis=analyses["ETHUSDT"],
            all_symbol_analyses=list(analyses.values()))
        opportunities = []
        for symbol in ("BTCUSDT", "ETHUSDT"):
            for direction in ("LONG", "SHORT"):
                coin_context = market_context.build_coin_market_context(
                    coin_analysis=analyses[symbol], btc_analysis=analyses["BTCUSDT"],
                    market_context=full_context, direction=direction)
                # Invoke the actual controller stages; memory/AI deliberately deferred.
                opportunity = analyse_opportunity(
                    symbol=symbol, direction=direction, current_price=prices[symbol],
                    multi_timeframe_candles=candle_sets[symbol],
                    full_market_context=coin_context, database_connection=None)
                confidence = opportunity.get("confidence_result", {})
                if not isinstance(confidence, dict) or confidence.get("component_scores", {}).get("technical") is None:
                    raise ValueError(symbol + " " + direction + " confidence stage failed")
                if confidence.get("eligible") and (float(confidence.get("final_confidence", 0)) < MINIMUM_SIGNAL_CONFIDENCE
                                                  or confidence.get("evidence_gates", {}).get("passed") is not True):
                    raise ValueError("Confidence safety gate violation")
                opportunities.append(opportunity)
                print(prefix + symbol + " " + direction + " " + json.dumps({
                    "score": confidence.get("final_confidence"),
                    "decision": confidence.get("decision"),
                    "eligible": confidence.get("eligible"),
                    "gate_reasons": confidence.get("evidence_gates", {}).get("reasons"),
                    "rejection_reason": confidence.get("rejection_reason")}, default=str), flush=True)
        result = process_analysis_batch(opportunities, recent_signal_times={})
        selected = result.get("selection", {}).get("selected", [])
        formatted = result.get("formatted_signals", [])
        if result.get("opportunity_count") != 4 or result.get("selected_count") != len(selected):
            raise ValueError("Selector batch count mismatch")
        if len(formatted) > len(selected):
            raise ValueError("Formatter output count exceeds selected count")
        for opportunity in selected:
            conf = opportunity.get("confidence_result", {})
            if (float(conf.get("final_confidence", 0)) < MINIMUM_SIGNAL_CONFIDENCE or
                    conf.get("eligible") is not True or
                    conf.get("evidence_gates", {}).get("passed") is not True):
                raise ValueError("Selected signal violates confidence gate")
        print(prefix + "selection " + json.dumps({
            "considered": len(opportunities), "selected": len(selected),
            "formatted": len(formatted)}, default=str), flush=True)
        print(prefix + "PASS (one shot; read only; no signal sent; no trade)", flush=True)
        return True
    except Exception as exc:
        print(prefix + "FAIL (" + type(exc).__name__ + ": " + str(exc) + ")", flush=True)
        return False


def run_read_only_database_diagnostic():
    """One-shot PostgreSQL connectivity check; no schema changes or data writes."""
    prefix = "DATABASE DIAGNOSTIC: "
    print(prefix + "START (read only; no writes)", flush=True)
    database_url = os.environ.get("SIGNALS2_DATABASE_URL", "").strip()
    if not database_url:
        print(prefix + "FAIL (SIGNALS2_DATABASE_URL is missing)", flush=True)
        return False
    connection = None
    try:
        import psycopg2
        # Set read-only before the first query; do not log connection details.
        connection = psycopg2.connect(database_url, connect_timeout=8)
        connection.set_session(readonly=True, autocommit=False)
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            result = cursor.fetchone()
        if result != (1,):
            raise RuntimeError("Unexpected database response")
        print(prefix + "PASS (SELECT 1; read only; no data written)", flush=True)
        return True
    except Exception as exc:
        # Never print exception messages: they may include database host or credentials.
        print(prefix + "FAIL (" + type(exc).__name__ + ")", flush=True)
        return False
    finally:
        if connection is not None:
            try:
                connection.rollback()
                connection.close()
            except Exception:
                pass


# ============================================================
# STEP 4: OPT-IN, ONE-SHOT MEMORY SCHEMA INITIALIZATION
# Creates the four Signals 2.0 tables and indexes ONLY.
# Does not store opportunities, fetch prices, send or trade.
# ============================================================
def run_memory_schema_diagnostic():
    prefix = "MEMORY SCHEMA DIAGNOSTIC: "
    print(prefix + "START (schema only; no opportunity data)", flush=True)
    if (not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED
            or memory_engine is None):
        print(prefix + "FAIL (safety flag or memory module unavailable)", flush=True)
        return False
    connection = None
    try:
        connection = memory_engine.connect()
        memory_engine.ensure_schema(connection)
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT table_name FROM information_schema.tables
                WHERE table_schema = current_schema()
                  AND table_name IN (
                    'signals2_opportunities', 'signals2_outcomes',
                    'signals2_market_snapshots', 'signals2_model_versions')
            """)
            names = {row[0] for row in cursor.fetchall()}
        if names != {'signals2_opportunities', 'signals2_outcomes',
                     'signals2_market_snapshots', 'signals2_model_versions'}:
            raise RuntimeError("Expected Signals 2.0 tables not all present")
        print(prefix + "PASS (4 tables verified; no opportunity data written)", flush=True)
        return True
    except Exception as exc:
        if connection is not None:
            try:
                connection.rollback()
            except Exception:
                pass
        # Do not log exception details; they could contain connection secrets.
        print(prefix + "FAIL (" + type(exc).__name__ + ")", flush=True)
        return False
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


# ============================================================
# STEP 4.7: OPT-IN SYNTHETIC MEMORY WRITE / READ DIAGNOSTIC
# Writes one clearly labelled test record; never sends or trades.
# ============================================================
def run_memory_storage_diagnostic():
    prefix = "MEMORY STORAGE DIAGNOSTIC: "
    print(prefix + "START (one synthetic record; no sends or trades)", flush=True)
    if (not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED
            or memory_engine is None):
        print(prefix + "FAIL (safety flag or memory module unavailable)", flush=True)
        return False
    connection = None
    try:
        # Stable timestamp makes a restart idempotent: ON CONFLICT DO NOTHING.
        from datetime import datetime as _datetime, timezone as _timezone
        test_time = _datetime(2026, 9, 22, 0, 0, tzinfo=_timezone.utc)
        test_symbol = "SIGNALS2TESTUSDT"
        test_direction = "LONG"
        test_id = memory_engine.build_opportunity_id(
            test_symbol, test_direction, test_time.isoformat())
        connection = memory_engine.connect()
        # Schema must already exist from Step 4.6. Do not initialize here.
        record_id = memory_engine.store_opportunity(
            conn=connection, symbol=test_symbol, direction=test_direction,
            entry_price=100.0, decision="SYNTHETIC_TEST_REJECTED",
            technical_features={"test_only": True},
            market_features={"test_only": True},
            raw_analysis={"test_only": True},
            raw_market_context={"test_only": True},
            final_confidence=0.0, rejection_reason="Step 4.7 synthetic test only",
            signal_sent=False, model_version="STEP4.7_TEST",
            strategy_version="STEP4.7_TEST", created_at=test_time)
        if record_id != test_id:
            raise RuntimeError("Synthetic ID mismatch")
        record = memory_engine.get_opportunity(connection, test_id)
        if (not record or record.get("symbol") != test_symbol
                or record.get("direction") != test_direction
                or record.get("decision") != "SYNTHETIC_TEST_REJECTED"
                or record.get("signal_sent") is not False
                or float(record.get("entry_price") or 0) != 100.0):
            raise RuntimeError("Synthetic opportunity readback mismatch")
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT symbol, direction, entry_price, outcome_complete
                FROM signals2_outcomes WHERE opportunity_id = %s
            """, (test_id,))
            outcome = cursor.fetchone()
            cursor.execute("""
                SELECT COUNT(*) FROM signals2_opportunities
                WHERE opportunity_id = %s
            """, (test_id,))
            count = cursor.fetchone()[0]
        if (not outcome or outcome[0] != test_symbol
                or outcome[1] != test_direction or float(outcome[2]) != 100.0
                or outcome[3] is not False or count != 1):
            raise RuntimeError("Synthetic outcome or duplicate check failed")
        print(prefix + "PASS (1 synthetic opportunity and matching pending outcome verified; no sends or trades)", flush=True)
        return True
    except Exception as exc:
        if connection is not None:
            try:
                connection.rollback()
            except Exception:
                pass
        # Do not log exception text; it could contain database credentials.
        print(prefix + "FAIL (" + type(exc).__name__ + ")", flush=True)
        return False
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


# ============================================================
# STEP 4.8: OPT-IN ONE-SHOT MARKET ANALYSIS -> MEMORY TEST
# Real public candles; saves four LONG/SHORT observations, including
# rejected candidates. No Telegram delivery or trade execution.
# ============================================================

# ============================================================
# ONE-OFF OBSERVATION COLLECTION (OPT-IN; NO SENDS OR TRADES)
# ============================================================

def run_one_off_observation_collection():
    """Collect BTC/ETH LONG/SHORT once, with completed-candle validation.

    The five-minute candle timestamp is the observation identity. A database
    advisory lock prevents concurrent copies of this diagnostic from racing.
    This is not a continuous scanner or a Telegram delivery test.
    """
    prefix = "OBSERVATION COLLECTION DIAGNOSTIC: "
    print(prefix + "START (one batch; no Telegram sends or trades)", flush=True)
    required = (bitget_market, technical_analysis, market_context,
                memory_engine, pattern_memory, confidence_engine,
                signal_selector, telegram_formatter)
    if (not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED
            or any(module is None for module in required)):
        print(prefix + "FAIL (safety flags or module unavailable)", flush=True)
        return False
    conn = None
    lock_acquired = False
    try:
        from datetime import timedelta
        import math
        frames = ("5m", "15m", "30m", "1H", "4H", "1D")
        analyses, candles_by_symbol, prices, candle_times = {}, {}, {}, {}
        # Fetch and validate *all* input data before any database write.
        for symbol in ("BTCUSDT", "ETHUSDT"):
            candles = bitget_market.get_multi_timeframe_candles(
                symbol=symbol, timeframes=frames, limit=200)
            if any(len(candles.get(frame, [])) < 55 for frame in frames):
                raise ValueError("Insufficient closed candle history: " + symbol)
            analysis = technical_analysis.analyze_symbol(
                symbol=symbol, multi_timeframe_candles=candles)
            if not all(analysis.get("timeframes", {}).get(frame, {}).get("valid")
                       for frame in frames):
                raise ValueError("Invalid timeframe analysis: " + symbol)
            price = float(candles["5m"][-1]["close"])
            if not math.isfinite(price) or price <= 0:
                raise ValueError("Invalid price: " + symbol)
            stamp = int(candles["5m"][-1]["timestamp"])
            if stamp <= 0 or stamp % 300000:
                raise ValueError("Invalid five-minute candle timestamp")
            analyses[symbol], candles_by_symbol[symbol] = analysis, candles
            prices[symbol], candle_times[symbol] = price, stamp
        if len(set(candle_times.values())) != 1:
            raise ValueError("BTC and ETH snapshots refer to different five-minute candles")
        # Observed time is the close of the common last fully closed 5m candle.
        observed_at = datetime.fromtimestamp(
            (next(iter(candle_times.values())) + 300000) / 1000, tz=timezone.utc)
        context = market_context.build_market_context(
            btc_analysis=analyses["BTCUSDT"], eth_analysis=analyses["ETHUSDT"],
            all_symbol_analyses=list(analyses.values()))
        conn = memory_engine.connect()
        # PostgreSQL session-level advisory lock, released in finally.
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (220250925,))
            lock_acquired = bool(cur.fetchone()[0])
        if not lock_acquired:
            print(prefix + "SKIPPED (another collection is running)", flush=True)
            return False
        with conn.cursor() as cur:
            cur.execute("""SELECT symbol, direction FROM signals2_opportunities
                           WHERE symbol IN ('BTCUSDT', 'ETHUSDT')
                             AND created_at >= %s AND created_at < %s""",
                        (observed_at, observed_at + timedelta(minutes=5)))
            existing = {(str(row[0]), str(row[1])) for row in cur.fetchall()}
        expected = {(symbol, direction) for symbol in ("BTCUSDT", "ETHUSDT")
                    for direction in ("LONG", "SHORT")}
        if existing & expected:
            print(prefix + "SKIPPED (this five-minute candle already has observations)", flush=True)
            return False
        opportunities = []
        for symbol in ("BTCUSDT", "ETHUSDT"):
            for direction in ("LONG", "SHORT"):
                coin_context = market_context.build_coin_market_context(
                    coin_analysis=analyses[symbol], btc_analysis=analyses["BTCUSDT"],
                    market_context=context, direction=direction)
                opportunity = analyse_opportunity(
                    symbol=symbol, direction=direction, current_price=prices[symbol],
                    multi_timeframe_candles=candles_by_symbol[symbol],
                    full_market_context=coin_context, database_connection=conn,
                    observed_at=observed_at, use_ai=False)
                confidence = opportunity.get("confidence_result") or {}
                score = float(confidence.get("final_confidence"))
                if not math.isfinite(score) or not 0 <= score <= 100:
                    raise ValueError("Invalid confidence score")
                if (confidence.get("component_scores") or {}).get("technical") is None:
                    raise ValueError("Missing technical confidence")
                if confidence.get("eligible") and (
                        score < MINIMUM_SIGNAL_CONFIDENCE or
                        (confidence.get("evidence_gates") or {}).get("passed") is not True):
                    raise ValueError("Confidence eligibility gate violation")
                opportunities.append(opportunity)
        batch = process_analysis_batch(opportunities, recent_signal_times={})
        if batch.get("opportunity_count") != 4:
            raise ValueError("Expected exactly four observations")
        result = store_analysis_batch(batch, database_connection=conn)
        if not result.get("stored") or result.get("count") != 4:
            raise RuntimeError("Observation storage incomplete")
        for opportunity, record_id in zip(opportunities, result["opportunity_ids"]):
            record = memory_engine.get_opportunity(conn, record_id)
            if (not record or record.get("signal_sent") is not False
                    or record.get("symbol") != opportunity["symbol"]
                    or record.get("direction") != opportunity["direction"]):
                raise RuntimeError("Stored observation readback mismatch")
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM signals2_outcomes WHERE opportunity_id=%s",
                            (record_id,))
                if cur.fetchone()[0] != 1:
                    raise RuntimeError("Missing outcome record")
            print(prefix + opportunity["symbol"] + " " + opportunity["direction"] +
                  "; confidence=" + str(opportunity["confidence_result"]["final_confidence"]) +
                  "; memory_usable=" + str(bool((opportunity.get("memory_analysis") or {}).get("memory_usable"))) +
                  "; sent=False", flush=True)
        print(prefix + "PASS (4 observations and outcome rows verified; no sends or trades)", flush=True)
        return True
    except Exception as exc:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        print(prefix + "FAIL (" + type(exc).__name__ + ")", flush=True)
        return False
    finally:
        if conn is not None:
            if lock_acquired:
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_unlock(%s)", (220250925,))
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass


# ============================================================
# CONTROLLED AUTOMATIC OBSERVATION COLLECTOR (OPT-IN)
# Default: ONE cycle only. Continuous mode requires explicit opt-in.
# Uses the already verified one-off collector, including its DB lock,
# five-minute candle identity, six-timeframe checks and readback.
# ============================================================
def run_automatic_observation_collector():
    import time
    prefix = "AUTO OBSERVATION: "
    if not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED:
        print(prefix + "BLOCKED (safety settings)", flush=True)
        return False
    continuous = os.environ.get("SIGNALS2_AUTO_OBSERVATION_CONTINUOUS", "").strip().lower() == "true"
    # Never start an unbounded loop by simply enabling the test switch.
    max_cycles = 0 if continuous else 1
    print(prefix + ("START (continuous, five-minute boundaries)" if continuous else
                    "START (one scheduled cycle only)"), flush=True)
    cycles = 0
    while max_cycles == 0 or cycles < max_cycles:
        # Start 30 seconds after the next UTC five-minute boundary to allow
        # Bitget to publish the just-closed candle. No requests during sleep.
        now = time.time()
        next_boundary = (int(now) // 300 + 1) * 300
        wait = max(0.0, next_boundary + 30 - now)
        print(prefix + "WAIT (" + str(int(wait)) + " seconds until next closed candle)", flush=True)
        time.sleep(wait)
        # Recheck safety before every cycle, including after a long wait.
        if LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED:
            print(prefix + "STOPPED (safety settings changed)", flush=True)
            return False
        cycles += 1
        print(prefix + "CYCLE " + str(cycles) + ": START", flush=True)
        try:
            passed = run_one_off_observation_collection()
        except Exception as exc:
            print(prefix + "CYCLE " + str(cycles) + ": FAIL (" + type(exc).__name__ + ")", flush=True)
            passed = False
        print(prefix + "CYCLE " + str(cycles) + ": " + ("PASS" if passed else "SKIPPED_OR_FAILED"), flush=True)
    print(prefix + "STOPPED (one scheduled cycle completed; no sends or trades)", flush=True)
    return True


# ============================================================
# CONTINUOUS OUTCOME TRACKING WORKER (OPT-IN WITH SCANNER)
#
# Purpose:
# - keep current integrated-model outcomes from being starved by the old backlog
# - still drain a controlled share of the legitimate historical backlog
# - exclude synthetic SIGNALS2* diagnostic symbols from public-market lookups
# - only process rows old enough for the final 24h checkpoint, allowing one
#   historical reconstruction to populate all required checkpoints at once
#
# Safety:
# - no Telegram sends
# - no trade execution
# - no confidence / AI / selector changes
# - PostgreSQL advisory lock prevents overlap with the hourly memory updater
# ============================================================

OUTCOME_WORKER_RECENT_LIMIT = 240
OUTCOME_WORKER_BACKLOG_LIMIT = 60
OUTCOME_WORKER_ADVISORY_LOCK = 220250926


def run_continuous_outcome_tracking_loop():
    prefix = "OUTCOME TRACKER WORKER: "

    if not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED:
        print(prefix + "BLOCKED (safety settings)", flush=True)
        return False

    if memory_engine is None or outcome_tracker is None:
        print(prefix + "BLOCKED (memory/outcome module unavailable)", flush=True)
        return False

    print(
        prefix +
        "START (hourly; recent integrated quota=" +
        str(OUTCOME_WORKER_RECENT_LIMIT) +
        "; backlog quota=" + str(OUTCOME_WORKER_BACKLOG_LIMIT) +
        "; mature >=24h5m only; no sends or trades)",
        flush=True,
    )

    update_health(
        outcome_worker_started=_utc_health_timestamp(),
        last_outcome_error=None,
        outcome_failures_consecutive=0,
    )
    print_health_heartbeat("outcome_worker_start")

    cycle = 0

    while True:
        # Run five minutes after each UTC hour. This keeps it away from the
        # hourly-memory collection at :00:30 and gives Bitget time to publish
        # the latest closed candles.
        now = time.time()
        next_hour = (int(now) // 3600 + 1) * 3600
        wait = max(0.0, next_hour + 300 - now)
        print(prefix + "WAIT (" + str(int(wait)) + " seconds until next cycle)", flush=True)
        time.sleep(wait)

        if LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED:
            print(prefix + "STOPPED (safety settings changed)", flush=True)
            return False

        cycle += 1
        connection = None
        lock_acquired = False
        started = time.monotonic()

        print(prefix + "CYCLE " + str(cycle) + ": START", flush=True)
        update_health(last_outcome_cycle=_utc_health_timestamp())

        try:
            connection = memory_engine.connect()

            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_try_advisory_lock(%s)",
                    (OUTCOME_WORKER_ADVISORY_LOCK,),
                )
                lock_acquired = bool(cursor.fetchone()[0])

            if not lock_acquired:
                print(
                    prefix + "CYCLE " + str(cycle) +
                    ": SKIPPED (another outcome updater is running)",
                    flush=True,
                )
                duration = round(time.monotonic() - started, 3)
                update_health(
                    last_outcome_duration_seconds=duration,
                    last_outcome_error=None,
                )
                print_health_heartbeat("outcome_worker_lock_skip")
                continue

            real_dict_cursor = __import__(
                "psycopg2.extras",
                fromlist=["RealDictCursor"],
            ).RealDictCursor

            # Quota A: protect the current integrated model from starvation.
            # We take the newest mature integrated rows first. At the scanner's
            # normal 20 opportunities / 5 minutes, 240 rows covers one hour of
            # newly maturing observations.
            with connection.cursor(cursor_factory=real_dict_cursor) as cursor:
                cursor.execute(
                    """
                    SELECT r.*
                    FROM signals2_outcomes r
                    JOIN signals2_opportunities o
                      ON o.opportunity_id = r.opportunity_id
                    WHERE r.outcome_complete = FALSE
                      AND r.opportunity_time <=
                          (NOW() AT TIME ZONE 'UTC') - INTERVAL '24 hours 5 minutes'
                      AND r.symbol NOT LIKE 'SIGNALS2%%'
                      AND o.model_version = 'SIGNALS2_AI_INTEGRATED_V1'
                    ORDER BY r.opportunity_time DESC
                    LIMIT %s
                    """,
                    (OUTCOME_WORKER_RECENT_LIMIT,),
                )
                recent_records = [dict(row) for row in cursor.fetchall()]

            recent_ids = [row["opportunity_id"] for row in recent_records]

            # Quota B: drain old legitimate rows without allowing them to
            # monopolise the worker. Synthetic diagnostic rows stay excluded.
            with connection.cursor(cursor_factory=real_dict_cursor) as cursor:
                if recent_ids:
                    cursor.execute(
                        """
                        SELECT r.*
                        FROM signals2_outcomes r
                        WHERE r.outcome_complete = FALSE
                          AND r.opportunity_time <=
                              (NOW() AT TIME ZONE 'UTC') - INTERVAL '24 hours 5 minutes'
                          AND r.symbol NOT LIKE 'SIGNALS2%%'
                          AND NOT (r.opportunity_id = ANY(%s))
                        ORDER BY r.opportunity_time ASC
                        LIMIT %s
                        """,
                        (recent_ids, OUTCOME_WORKER_BACKLOG_LIMIT),
                    )
                else:
                    cursor.execute(
                        """
                        SELECT r.*
                        FROM signals2_outcomes r
                        WHERE r.outcome_complete = FALSE
                          AND r.opportunity_time <=
                              (NOW() AT TIME ZONE 'UTC') - INTERVAL '24 hours 5 minutes'
                          AND r.symbol NOT LIKE 'SIGNALS2%%'
                        ORDER BY r.opportunity_time ASC
                        LIMIT %s
                        """,
                        (OUTCOME_WORKER_BACKLOG_LIMIT,),
                    )
                backlog_records = [dict(row) for row in cursor.fetchall()]

            records = recent_records + backlog_records
            updated = 0
            completed = 0
            waiting = 0
            errors = 0

            print(
                prefix + "CYCLE " + str(cycle) +
                ": QUEUE recent=" + str(len(recent_records)) +
                "; backlog=" + str(len(backlog_records)) +
                "; total=" + str(len(records)),
                flush=True,
            )

            for record in records:
                try:
                    result = outcome_tracker.update_one_outcome(connection, record)
                    updated += int(bool(result.get("updated")))

                    with connection.cursor() as cursor:
                        cursor.execute(
                            "SELECT outcome_complete FROM signals2_outcomes "
                            "WHERE opportunity_id=%s",
                            (record["opportunity_id"],),
                        )
                        row = cursor.fetchone()

                    is_complete = bool(row and row[0])
                    completed += int(is_complete)
                    waiting += int(not is_complete)

                except Exception as exc:
                    errors += 1
                    try:
                        connection.rollback()
                    except Exception:
                        pass
                    print(
                        prefix + "RECORD ERROR symbol=" +
                        str(record.get("symbol")) +
                        "; type=" + type(exc).__name__,
                        flush=True,
                    )

            duration = round(time.monotonic() - started, 3)
            print(
                prefix + "CYCLE " + str(cycle) +
                ": OUTCOMES checked=" + str(len(records)) +
                "; updated=" + str(updated) +
                "; completed=" + str(completed) +
                "; waiting=" + str(waiting) +
                "; errors=" + str(errors) +
                "; duration_seconds=" + str(duration),
                flush=True,
            )
            print(
                prefix + "CYCLE " + str(cycle) +
                ": PASS (no sends or trades)",
                flush=True,
            )
            update_health(
                last_outcome_success=_utc_health_timestamp(),
                last_outcome_duration_seconds=duration,
                last_outcome_error=None,
                outcome_failures_consecutive=0,
            )
            print_health_heartbeat("outcome_worker")

        except Exception as exc:
            if connection is not None:
                try:
                    connection.rollback()
                except Exception:
                    pass

            detail = str(exc).replace("\n", " ").replace("\r", " ")[:500]
            for secret_name in (
                "SIGNALS2_DATABASE_URL", "DATABASE_URL",
                "BITGET_API_KEY", "BITGET_SECRET_KEY",
                "BITGET_PASSPHRASE", "OPENAI_API_KEY",
            ):
                secret_value = os.environ.get(secret_name)
                if secret_value:
                    detail = detail.replace(secret_value, "[REDACTED]")

            duration = round(time.monotonic() - started, 3)
            with _health_lock:
                _health_state["outcome_failures_consecutive"] += 1
            update_health(
                last_outcome_duration_seconds=duration,
                last_outcome_error=type(exc).__name__,
            )
            print_health_heartbeat("outcome_worker_failure")

            print(
                prefix + "CYCLE " + str(cycle) + ": FAIL (" +
                type(exc).__name__ + "): " + detail,
                flush=True,
            )

        finally:
            if connection is not None:
                if lock_acquired:
                    try:
                        with connection.cursor() as cursor:
                            cursor.execute(
                                "SELECT pg_advisory_unlock(%s)",
                                (OUTCOME_WORKER_ADVISORY_LOCK,),
                            )
                    except Exception:
                        pass
                try:
                    connection.close()
                except Exception:
                    pass


# ============================================================
# HOURLY MEMORY LEARNING LOOP (OPT-IN)
# Collects one BTC/ETH LONG/SHORT observation batch per hour and then
# completes mature outcomes once they are at least 24h + 5m old.
# This avoids the old five-minute continuous collector (~1,152 rows/day).
# No Telegram sends, live scanning, AI calls or trade execution.
# ============================================================
def run_hourly_memory_learning_loop():
    import time
    prefix = "HOURLY MEMORY LOOP: "
    if not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED:
        print(prefix + "BLOCKED (safety settings)", flush=True)
        return False
    if memory_engine is None or outcome_tracker is None:
        print(prefix + "BLOCKED (memory/outcome module unavailable)", flush=True)
        return False

    print(prefix + "START (hourly; 4 observations/cycle; mature outcomes only; no sends or trades)", flush=True)
    cycle = 0
    while True:
        # Run 30 seconds after the next UTC hour so the latest closed candles
        # are available from Bitget. Sleeping performs no API or DB activity.
        now = time.time()
        next_hour = (int(now) // 3600 + 1) * 3600
        wait = max(0.0, next_hour + 30 - now)
        print(prefix + "WAIT (" + str(int(wait)) + " seconds until next hourly cycle)", flush=True)
        time.sleep(wait)

        if LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED:
            print(prefix + "STOPPED (safety settings changed)", flush=True)
            return False

        cycle += 1
        memory_cycle_started = time.monotonic()
        print(prefix + "CYCLE " + str(cycle) + ": START", flush=True)

        try:
            collected = run_one_off_observation_collection()
            print(prefix + "CYCLE " + str(cycle) + ": COLLECTION " +
                  ("PASS" if collected else "SKIPPED_OR_FAILED"), flush=True)
        except Exception as exc:
            print(prefix + "CYCLE " + str(cycle) + ": COLLECTION FAIL (" +
                  type(exc).__name__ + ")", flush=True)

        connection = None
        lock_acquired = False
        try:
            connection = memory_engine.connect()
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(%s)", (220250926,))
                lock_acquired = bool(cursor.fetchone()[0])
            if not lock_acquired:
                print(prefix + "CYCLE " + str(cycle) + ": OUTCOMES SKIPPED (another updater is running)", flush=True)
                continue

            # Only touch observations old enough for the final 24h checkpoint.
            # A small 5m buffer avoids asking for a candle that may not yet be closed.
            with connection.cursor(cursor_factory=__import__(
                    "psycopg2.extras", fromlist=["RealDictCursor"]).RealDictCursor) as cursor:
                cursor.execute("""
                    SELECT r.*
                    FROM signals2_outcomes r
                    WHERE r.outcome_complete = FALSE
                      AND r.opportunity_time <= (NOW() AT TIME ZONE 'UTC') - INTERVAL '24 hours 5 minutes'
                      -- Never feed synthetic diagnostics to Bitget. Step 4.7
                      -- deliberately stores SIGNALS2TESTUSDT, which is not a
                      -- real exchange symbol and must stay outside learning.
                      AND r.symbol NOT LIKE 'SIGNALS2%'
                    ORDER BY r.opportunity_time ASC
                    LIMIT 24
                """)
                records = [dict(row) for row in cursor.fetchall()]

            updated = completed = waiting = 0
            for record in records:
                result = outcome_tracker.update_one_outcome(connection, record)
                updated += int(bool(result.get("updated")))
                with connection.cursor() as cursor:
                    cursor.execute("SELECT outcome_complete FROM signals2_outcomes WHERE opportunity_id=%s",
                                   (record["opportunity_id"],))
                    row = cursor.fetchone()
                is_complete = bool(row and row[0])
                completed += int(is_complete)
                waiting += int(not is_complete)

            print(prefix + "CYCLE " + str(cycle) + ": OUTCOMES checked=" +
                  str(len(records)) + "; updated=" + str(updated) +
                  "; completed=" + str(completed) + "; waiting=" + str(waiting), flush=True)
            memory_duration = round(time.monotonic() - memory_cycle_started, 3)
            update_health(
                last_memory_cycle=_utc_health_timestamp(),
                last_memory_duration_seconds=memory_duration,
                last_error=None,
                memory_failures_consecutive=0,
            )
            print(prefix + "CYCLE " + str(cycle) + ": PASS (no sends or trades)", flush=True)
            print_health_heartbeat("memory")
            watchdog_status("memory")
        except Exception as exc:
            if redis_cycle_lock_acquired and redis_cycle_token is not None:
                release_scanner_cycle_lock(redis_cycle_token)
                redis_cycle_lock_acquired = False
                print(
                    prefix + "REDIS CYCLE LOCK RELEASED AFTER FAILURE token=" +
                    redis_cycle_token,
                    flush=True,
                )

            if connection is not None:
                try:
                    connection.rollback()
                except Exception:
                    pass
            # Outcome failures must be diagnosable without exposing secrets.
            # Exception text from this path is generated by our DB/public-market
            # code; redact any configured secrets defensively before logging it.
            detail = str(exc).replace("\n", " ").replace("\r", " ")[:500]
            for secret_name in ("SIGNALS2_DATABASE_URL", "DATABASE_URL",
                                "BITGET_API_KEY", "BITGET_SECRET_KEY",
                                "BITGET_PASSPHRASE", "OPENAI_API_KEY"):
                secret_value = os.environ.get(secret_name)
                if secret_value:
                    detail = detail.replace(secret_value, "[REDACTED]")
            memory_duration = round(time.monotonic() - memory_cycle_started, 3)
            with _health_lock:
                _health_state["memory_failures_consecutive"] += 1
            update_health(
                last_memory_cycle=_utc_health_timestamp(),
                last_memory_duration_seconds=memory_duration,
                last_error="memory:" + type(exc).__name__,
            )
            print_health_heartbeat("memory_failure")
            watchdog_status("memory_failure")
            print(prefix + "CYCLE " + str(cycle) + ": OUTCOMES FAIL (" +
                  type(exc).__name__ + "): " + detail, flush=True)
        finally:
            if connection is not None:
                if lock_acquired:
                    try:
                        with connection.cursor() as cursor:
                            cursor.execute("SELECT pg_advisory_unlock(%s)", (220250926,))
                    except Exception:
                        pass
                try:
                    connection.close()
                except Exception:
                    pass


def run_market_memory_diagnostic():
    prefix = "MARKET MEMORY DIAGNOSTIC: "
    print(prefix + "START (4 market observations; database writes; no sends or trades)", flush=True)
    required = (bitget_market, technical_analysis, market_context,
                confidence_engine, signal_selector, telegram_formatter, memory_engine)
    if (not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED
            or any(module is None for module in required)):
        print(prefix + "FAIL (safety flags or required module unavailable)", flush=True)
        return False
    connection = None
    try:
        frames = ("5m", "15m", "30m", "1H", "4H", "1D")
        analyses, candles_by_symbol, prices = {}, {}, {}
        for symbol in ("BTCUSDT", "ETHUSDT"):
            candles = bitget_market.get_multi_timeframe_candles(
                symbol=symbol, timeframes=frames, limit=200)
            if any(len(candles.get(frame, [])) < 55 for frame in frames):
                raise ValueError("Insufficient candle history for " + symbol)
            analysis = technical_analysis.analyze_symbol(
                symbol=symbol, multi_timeframe_candles=candles)
            if not all(analysis.get("timeframes", {}).get(frame, {}).get("valid") for frame in frames):
                raise ValueError("Invalid technical timeframe for " + symbol)
            price = float(candles["5m"][-1]["close"])
            if not __import__("math").isfinite(price) or price <= 0:
                raise ValueError("Invalid price for " + symbol)
            analyses[symbol], candles_by_symbol[symbol], prices[symbol] = analysis, candles, price
        context = market_context.build_market_context(
            btc_analysis=analyses["BTCUSDT"], eth_analysis=analyses["ETHUSDT"],
            all_symbol_analyses=list(analyses.values()))
        observed_at = utc_now()
        opportunities = []
        for symbol in ("BTCUSDT", "ETHUSDT"):
            for direction in ("LONG", "SHORT"):
                coin_context = market_context.build_coin_market_context(
                    coin_analysis=analyses[symbol], btc_analysis=analyses["BTCUSDT"],
                    market_context=context, direction=direction)
                opportunity = analyse_opportunity(
                    symbol=symbol, direction=direction, current_price=prices[symbol],
                    multi_timeframe_candles=candles_by_symbol[symbol],
                    full_market_context=coin_context, database_connection=None,
                    observed_at=observed_at)
                confidence = opportunity.get("confidence_result") or {}
                if confidence.get("component_scores", {}).get("technical") is None:
                    raise ValueError("Confidence analysis missing for " + symbol + " " + direction)
                score = float(confidence.get("final_confidence", 0))
                if not __import__("math").isfinite(score) or score < 0 or score > 100:
                    raise ValueError("Invalid confidence score")
                if confidence.get("eligible") and (score < MINIMUM_SIGNAL_CONFIDENCE or
                        confidence.get("evidence_gates", {}).get("passed") is not True):
                    raise ValueError("Confidence safety gate violation")
                opportunities.append(opportunity)
        batch = process_analysis_batch(opportunities, recent_signal_times={})
        selected = batch.get("selection", {}).get("selected", [])
        if batch.get("opportunity_count") != 4 or len(selected) != batch.get("selected_count"):
            raise ValueError("Selector count mismatch")
        # A selected candidate is NOT a sent signal. Preserve that distinction.
        connection = memory_engine.connect()
        stored_ids = []
        for opportunity in opportunities:
            confidence = opportunity["confidence_result"]
            components = confidence.get("component_scores") or {}
            technical = opportunity.get("technical_analysis") or {}
            market = opportunity.get("market_context") or {}
            try:
                tech_features = technical_analysis.build_feature_vector(technical) or {}
            except Exception:
                tech_features = {}
            try:
                market_features = market_context.build_context_features(market) or {}
            except Exception:
                market_features = {}
            if not isinstance(tech_features, dict) or not isinstance(market_features, dict):
                raise ValueError("Feature extraction returned invalid type")
            record_id = memory_engine.store_opportunity(
                conn=connection, symbol=opportunity["symbol"],
                direction=opportunity["direction"],
                entry_price=opportunity["entry_price"],
                decision=str(confidence.get("decision") or "REJECTED"),
                technical_features=tech_features, market_features=market_features,
                raw_analysis=technical, raw_market_context=market,
                final_confidence=float(confidence["final_confidence"]),
                technical_confidence=components.get("technical"),
                memory_confidence=components.get("memory"),
                ai_confidence=components.get("ai"),
                market_confidence=components.get("market"),
                rejection_reason=confidence.get("rejection_reason"),
                signal_sent=False, ai_analysis=opportunity.get("ai_result") or {},
                model_version="STEP4.8_NO_AI", strategy_version="STEP4.8_MARKET_MEMORY_TEST",
                created_at=opportunity["observed_at"])
            record = memory_engine.get_opportunity(connection, record_id)
            if (not record or record.get("symbol") != opportunity["symbol"]
                    or record.get("direction") != opportunity["direction"]
                    or record.get("signal_sent") is not False):
                raise RuntimeError("Opportunity readback mismatch")
            with connection.cursor() as cursor:
                cursor.execute("SELECT COUNT(*) FROM signals2_outcomes WHERE opportunity_id = %s", (record_id,))
                if cursor.fetchone()[0] != 1:
                    raise RuntimeError("Missing matching outcome")
            stored_ids.append(record_id)
            print(prefix + opportunity["symbol"] + " " + opportunity["direction"] +
                  " stored; confidence=" + str(confidence["final_confidence"]) +
                  "; decision=" + str(confidence.get("decision")), flush=True)
        if len(set(stored_ids)) != 4:
            raise RuntimeError("Duplicate opportunity IDs")
        print(prefix + "PASS (4 market observations and matching outcomes verified; no sends or trades)", flush=True)
        return True
    except Exception as exc:
        if connection is not None:
            try:
                connection.rollback()
            except Exception:
                pass
        # Do not print exception content; it could contain database credentials.
        print(prefix + "FAIL (" + type(exc).__name__ + ")", flush=True)
        return False
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


def run_outcome_tracking_diagnostic():
    """One-shot follow-up for only Step 4.8 records; never scans or sends."""
    prefix = "OUTCOME TRACKING DIAGNOSTIC: "
    print(prefix + "START (Step 4.8 observations only; no sends or trades)", flush=True)
    if (not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED
            or memory_engine is None or outcome_tracker is None or bitget_market is None):
        print(prefix + "FAIL (safety flags or required module unavailable)", flush=True)
        return False
    connection = None
    try:
        connection = memory_engine.connect()
        with connection.cursor(cursor_factory=__import__("psycopg2.extras", fromlist=["RealDictCursor"]).RealDictCursor) as cursor:
            cursor.execute("""
                SELECT * FROM signals2_outcomes
                WHERE opportunity_id IN (
                    SELECT opportunity_id FROM signals2_opportunities
                    WHERE strategy_version = %s AND symbol IN ('BTCUSDT', 'ETHUSDT')
                ) ORDER BY opportunity_time ASC
            """, ("STEP4.8_MARKET_MEMORY_TEST",))
            records = [dict(row) for row in cursor.fetchall()]
        if len(records) != 4 or {(r["symbol"], r["direction"]) for r in records} != {
                ("BTCUSDT", "LONG"), ("BTCUSDT", "SHORT"),
                ("ETHUSDT", "LONG"), ("ETHUSDT", "SHORT")}:
            raise ValueError("Expected exactly four distinct Step 4.8 records")
        checked = updated = waiting = completed = 0
        for record in records:
            # update_one_outcome fetches public closed candles and updates this record only.
            result = outcome_tracker.update_one_outcome(connection, record)
            checked += 1
            updated += int(bool(result.get("updated")))
            waiting += int(not result.get("updated"))
            completed += int(bool(result.get("complete")))
            with connection.cursor() as cursor:
                cursor.execute("SELECT price_1m, price_5m, price_10m, price_30m, price_1h, price_4h, price_12h, price_24h, outcome_complete FROM signals2_outcomes WHERE opportunity_id = %s", (record["opportunity_id"],))
                row = cursor.fetchone()
            if row is None or (row[-1] and any(value is None for value in row[:-1])):
                raise RuntimeError("Outcome readback invalid")
            checkpoints = sum(value is not None for value in row[:-1])
            print(prefix + str(record["symbol"]) + " " + str(record["direction"]) +
                  "; checkpoints=" + str(checkpoints) + "; updated=" +
                  str(bool(result.get("updated"))) + "; complete=" + str(bool(row[-1])), flush=True)
        print(prefix + "PASS (checked=" + str(checked) + "; updated=" + str(updated) +
              "; waiting=" + str(waiting) + "; completed=" + str(completed) +
              "; no sends or trades)", flush=True)
        return True
    except Exception as exc:
        if connection is not None:
            try:
                connection.rollback()
            except Exception:
                pass
        print(prefix + "FAIL (" + type(exc).__name__ + ")", flush=True)
        return False
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass



# ============================================================
# STEP 4.10: OPT-IN, ONE-SHOT PATTERN MEMORY DIAGNOSTIC
# Read-only database check + in-memory synthetic calculation.
# No synthetic database writes, Telegram, scanning or trades.
# ============================================================
def run_pattern_memory_diagnostic():
    prefix = "PATTERN MEMORY DIAGNOSTIC: "
    print(prefix + "START (read-only history; synthetic calculations only)", flush=True)
    if (not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED
            or memory_engine is None or pattern_memory is None):
        print(prefix + "FAIL (safety flags or required module unavailable)", flush=True)
        return False
    connection = None
    try:
        from datetime import timedelta
        import psycopg2
        now = utc_now()
        connection = memory_engine.connect()
        connection.set_session(readonly=True, autocommit=False)
        # Real historical analysis: pending observations must not count as evidence.
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT COUNT(*), COUNT(*) FILTER (WHERE r.outcome_complete = TRUE)
                FROM signals2_opportunities o
                JOIN signals2_outcomes r ON r.opportunity_id = o.opportunity_id
                WHERE o.strategy_version = %s
                  AND o.symbol IN ('BTCUSDT', 'ETHUSDT')
            """, ("STEP4.8_MARKET_MEMORY_TEST",))
            real_count, completed_count = cursor.fetchone()
        if real_count != 4:
            raise ValueError("Expected exactly four Step 4.8 observations")
        print(prefix + "real observations=4; completed=" + str(completed_count), flush=True)
        if completed_count > 4:
            raise ValueError("Invalid completed outcome count")
        # Test the actual database-backed matcher. It must not use the pending records.
        real = pattern_memory.analyze_pattern_memory(
            conn=connection, symbol="BTCUSDT", direction="LONG",
            technical_features={}, market_features={}, opportunity_time=now)
        if real.get("memory_usable") is not False or real.get("memory_score") is not None:
            raise ValueError("Real memory should remain unavailable with insufficient evidence")
        print(prefix + "real memory correctly unavailable (insufficient matches)", flush=True)
        # Pure in-memory examples: exercise actual similarity, sample and scoring functions.
        features = {name: 1.0 for name in list(pattern_memory.FEATURE_WEIGHTS)[:12]}
        historical = []
        for index in range(12):
            historical.append({
                "symbol": "BTCUSDT", "direction": "LONG",
                "created_at": now - timedelta(days=index + 1),
                "technical_features": features, "market_features": {},
                "return_1m_pct": 0.2 if index % 3 else -0.1,
                "direction_correct_1m": index % 3 != 0,
                "return_5m_pct": 0.3 if index % 3 else -0.2,
                "direction_correct_5m": index % 3 != 0,
            })
        matches = [pattern_memory.score_historical_match(
            "BTCUSDT", "LONG", features, now, row) for row in historical]
        if any(match is None for match in matches):
            raise ValueError("Identical synthetic patterns did not match")
        quality = pattern_memory.sample_quality(matches)
        horizons = {h: pattern_memory.analyze_horizon(matches, h)
                    for h in pattern_memory.OUTCOME_WEIGHTS}
        score = pattern_memory.calculate_memory_evidence_score(horizons, quality)
        if (not quality.get("memory_usable") or score is None or not (0 <= score <= 100)
                or horizons["1m"]["sample_size"] != 12
                or horizons["24h"]["sample_size"] != 0):
            raise ValueError("Synthetic memory scoring or missing-horizon handling failed")
        print(prefix + "synthetic 12 matches; effective_n=" +
              str(quality["effective_sample_size"]) + "; score=" + str(score), flush=True)
        # Opposite-direction records must not support a LONG prediction.
        opposite = pattern_memory.score_historical_match(
            "BTCUSDT", "LONG", features, now, dict(historical[0], direction="SHORT"))
        if opposite is not None:
            raise ValueError("Opposite direction incorrectly included")
        # A future record must never support a historical prediction.
        future = pattern_memory.score_historical_match(
            "BTCUSDT", "LONG", features, now,
            dict(historical[0], created_at=now + timedelta(days=1)))
        if future is not None:
            raise ValueError("Future record incorrectly included")
        print(prefix + "PASS (real DB read-only; synthetic score valid; no sends or trades)", flush=True)
        return True
    except Exception as exc:
        # Never log exception text: database exceptions may contain credentials.
        print(prefix + "FAIL (" + type(exc).__name__ + ")", flush=True)
        return False
    finally:
        if connection is not None:
            try:
                connection.rollback()
                connection.close()
            except Exception:
                pass

# ============================================================
# STEP 4.11: OPT-IN HISTORICAL CANDLE AND OUTCOME DIAGNOSTIC
# Public GET data; only the four existing Step 4.8 outcomes may be updated.
# ============================================================
def run_step411_historical_diagnostic():
    prefix = "STEP 4.11 DIAGNOSTIC: "
    print(prefix + "START (public historical candles; four existing outcomes only)", flush=True)
    if (not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED
            or bitget_market is None or outcome_tracker is None or memory_engine is None):
        print(prefix + "FAIL (safety flags or missing module)", flush=True)
        return False
    connection = None
    try:
        minute = 60_000
        # Exercise actual paginated endpoint across a page boundary, on closed minutes.
        end_ms = (int(time.time() * 1000) // minute - 2) * minute
        start_ms = end_ms - 181 * minute
        candles = bitget_market.get_historical_1m_candles("BTCUSDT", start_ms, end_ms)
        if len(candles) != 181 or any(c["timestamp"] != start_ms + i * minute
                                       for i, c in enumerate(candles)):
            raise ValueError("Historical page continuity or count mismatch")
        print(prefix + "historical BTCUSDT 181 closed minutes: PASS (pagination)", flush=True)
        connection = memory_engine.connect()
        with connection.cursor(cursor_factory=__import__("psycopg2.extras", fromlist=["RealDictCursor"]).RealDictCursor) as cursor:
            cursor.execute("""
                SELECT r.* FROM signals2_outcomes r
                JOIN signals2_opportunities o ON o.opportunity_id = r.opportunity_id
                WHERE o.strategy_version = %s AND o.symbol IN ('BTCUSDT','ETHUSDT')
                ORDER BY r.opportunity_time ASC
            """, ("STEP4.8_MARKET_MEMORY_TEST",))
            records = [dict(row) for row in cursor.fetchall()]
        if len(records) != 4 or {(r["symbol"], r["direction"]) for r in records} != {
                ("BTCUSDT", "LONG"), ("BTCUSDT", "SHORT"),
                ("ETHUSDT", "LONG"), ("ETHUSDT", "SHORT")}:
            raise ValueError("Expected exactly four Step 4.8 outcomes")
        completed = updated = waiting = 0
        for record in records:
            result = outcome_tracker.update_one_outcome(connection, record)
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT price_1m, price_5m, price_10m, price_30m, price_1h,
                           price_4h, price_12h, price_24h, outcome_complete
                    FROM signals2_outcomes WHERE opportunity_id = %s
                """, (record["opportunity_id"],))
                row = cursor.fetchone()
            if row is None or (row[-1] and any(v is None for v in row[:-1])):
                raise ValueError("Incomplete outcome incorrectly marked complete")
            updated += int(bool(result.get("updated")))
            waiting += int(not result.get("updated"))
            completed += int(bool(row[-1]))
            print(prefix + str(record["symbol"]) + " " + str(record["direction"]) +
                  "; checkpoints=" + str(sum(v is not None for v in row[:-1])) +
                  "; complete=" + str(bool(row[-1])), flush=True)
        print(prefix + "PASS (historical pagination verified; outcomes checked=4; updated=" +
              str(updated) + "; waiting=" + str(waiting) + "; completed=" +
              str(completed) + "; no sends or trades)", flush=True)
        return True
    except Exception as exc:
        if connection is not None:
            try:
                connection.rollback()
            except Exception:
                pass
        # Give enough sanitized detail to diagnose public historical-data
        # failures without exposing credentials or database connection strings.
        detail = str(exc).replace("\n", " ").replace("\r", " ")[:500]
        for secret_name in ("SIGNALS2_DATABASE_URL", "DATABASE_URL",
                            "BITGET_API_KEY", "BITGET_SECRET_KEY",
                            "BITGET_PASSPHRASE", "OPENAI_API_KEY"):
            secret_value = os.environ.get(secret_name)
            if secret_value:
                detail = detail.replace(secret_value, "[REDACTED]")
        print(prefix + "FAIL (" + type(exc).__name__ + "): " + detail, flush=True)
        return False
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


# ============================================================
# STEP 4.12: OPT-IN DATABASE BATCH STORAGE DIAGNOSTIC
# Synthetic BTC/ETH observations, no market scanning or sending.
# ============================================================
def run_step412_batch_memory_diagnostic():
    prefix = "STEP 4.12 DIAGNOSTIC: "
    print(prefix + "START (synthetic batch; no sends or trades)", flush=True)
    if (not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED
            or any(module is None for module in
                   (memory_engine, technical_analysis, market_context))):
        print(prefix + "FAIL (safety flags or missing module)", flush=True)
        return False
    connection = None
    try:
        # Fixed timestamp means redeploying this diagnostic cannot duplicate rows.
        test_time = datetime(2026, 9, 23, 0, 0, tzinfo=timezone.utc)
        examples = []
        for symbol in ("SIGNALS2STEP412BTC", "SIGNALS2STEP412ETH"):
            for direction in ("LONG", "SHORT"):
                examples.append({
                    "symbol": symbol, "direction": direction,
                    "entry_price": 100.0, "observed_at": test_time,
                    "technical_analysis": {}, "market_context": {},
                    "ai_result": {"available": False},
                    "confidence_result": {
                        "final_confidence": 50.0,
                        "component_scores": {},
                        "rejection_reason": "Step 4.12 synthetic test only",
                    },
                })
        batch = {"opportunity_count": 4,
                 "opportunities": examples,
                 "selection": {"selected": [], "rejected": examples},
                 "formatted_signals": []}
        connection = memory_engine.connect()
        result = store_analysis_batch(batch, database_connection=connection)
        if not result.get("stored") or result.get("count") != 4:
            raise ValueError("Batch storage count mismatch")
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT COUNT(*), COUNT(r.opportunity_id),
                       COUNT(*) FILTER (WHERE o.signal_sent = FALSE),
                       COUNT(*) FILTER (WHERE o.decision = 'REJECTED')
                FROM signals2_opportunities o
                LEFT JOIN signals2_outcomes r ON r.opportunity_id = o.opportunity_id
                WHERE o.opportunity_id = ANY(%s)
            """, (result["opportunity_ids"],))
            counts = cursor.fetchone()
        if counts != (4, 4, 4, 4):
            raise ValueError("Database readback mismatch")
        print(prefix + "PASS (4 synthetic opportunities + outcomes; no sends or trades)", flush=True)
        return True
    except Exception as exc:
        if connection is not None:
            try:
                connection.rollback()
            except Exception:
                pass
        print(prefix + "FAIL (" + type(exc).__name__ + ")", flush=True)
        return False
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


# ============================================================
# STEP 5.1: OPT-IN, SYNTHETIC, ONE-SHOT OPENAI DIAGNOSTIC
# Never fetches prices, writes to the database, sends or trades.
# ============================================================
def run_ai_one_shot_diagnostic():
    prefix = "AI ONE-SHOT DIAGNOSTIC: "
    print(prefix + "START (synthetic evidence; at most one API call)", flush=True)
    if (not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED
            or ai_analyst is None):
        print(prefix + "FAIL (safety flags or analyst unavailable)", flush=True)
        return False
    if os.environ.get("SIGNALS2_AI_ENABLED", "").strip().lower() != "true":
        print(prefix + "UNAVAILABLE (SIGNALS2_AI_ENABLED is not true)", flush=True)
        return False
    try:
        result = ai_analyst.analyze_with_ai(
            symbol="BTCUSDT", direction="LONG", current_price=100.0,
            technical_analysis={"timeframes": {"1h": "synthetic mixed"}},
            market_context={"regime": "synthetic uncertain"},
            memory_analysis={"memory_usable": False},
        )
        if not isinstance(result, dict) or not result.get("available"):
            reason = result.get("reasoning_summary", "unknown") if isinstance(result, dict) else "invalid result"
            # Do not print request details, API keys or full response.
            print(prefix + "UNAVAILABLE (" + str(reason)[:200] + ")", flush=True)
            return False
        score = result.get("ai_score")
        if score is None or not 0 <= float(score) <= 100:
            print(prefix + "FAIL (invalid evidence score)", flush=True)
            return False
        print(prefix + "PASS (structured response validated; no sends or trades)", flush=True)
        return True
    except Exception as exc:
        print(prefix + "FAIL (" + type(exc).__name__ + ")", flush=True)
        return False


# ============================================================
# STEP 5.5: OPT-IN REAL-MARKET AI DIAGNOSTIC
# Exactly one BTCUSDT LONG analysis; no database, sends or trades.
# WARNING: Startup opt-in can repeat on container restarts. Reset
# BOTH flags immediately after the test.
# ============================================================
def run_real_market_ai_diagnostic():
    prefix = "REAL MARKET AI DIAGNOSTIC: "
    print(prefix + "START (BTCUSDT LONG; one AI request maximum)", flush=True)
    required = (bitget_market, technical_analysis, market_context, ai_analyst,
                confidence_engine)
    if (not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED
            or any(module is None for module in required)):
        print(prefix + "FAIL (safety flags or missing module)", flush=True)
        return False
    if os.environ.get("SIGNALS2_AI_ENABLED", "").strip().lower() != "true":
        print(prefix + "UNAVAILABLE (AI connection disabled)", flush=True)
        return False
    try:
        frames = ("5m", "15m", "30m", "1H", "4H", "1D")
        analyses, prices = {}, {}
        for symbol in ("BTCUSDT", "ETHUSDT"):
            candles = bitget_market.get_multi_timeframe_candles(
                symbol=symbol, timeframes=frames, limit=200)
            if any(len(candles.get(frame, [])) < 55 for frame in frames):
                raise ValueError("Insufficient closed candles for " + symbol)
            analysis = technical_analysis.analyze_symbol(
                symbol=symbol, multi_timeframe_candles=candles)
            if not all(analysis.get("timeframes", {}).get(frame, {}).get("valid") for frame in frames):
                raise ValueError("Invalid timeframe for " + symbol)
            price = float(candles["5m"][-1]["close"])
            if not __import__("math").isfinite(price) or price <= 0:
                raise ValueError("Invalid closed price")
            analyses[symbol], prices[symbol] = analysis, price
        full_context = market_context.build_market_context(
            btc_analysis=analyses["BTCUSDT"], eth_analysis=analyses["ETHUSDT"],
            all_symbol_analyses=list(analyses.values()))
        coin_context = market_context.build_coin_market_context(
            coin_analysis=analyses["BTCUSDT"], btc_analysis=analyses["BTCUSDT"],
            market_context=full_context, direction="LONG")
        # Call the AI once directly, with real evidence and unavailable memory.
        # Do not invoke the normal multi-opportunity controller or any storage.
        result = ai_analyst.analyze_with_ai(
            symbol="BTCUSDT", direction="LONG", current_price=prices["BTCUSDT"],
            technical_analysis=analyses["BTCUSDT"], market_context=coin_context,
            memory_analysis={"memory_usable": False, "memory_score": None})
        if not isinstance(result, dict) or result.get("available") is not True:
            print(prefix + "UNAVAILABLE (" + str(
                result.get("reasoning_summary", "unknown") if isinstance(result, dict)
                else "invalid result")[:180] + ")", flush=True)
            return False
        score = float(result.get("ai_score"))
        if not __import__("math").isfinite(score) or not 0 <= score <= 100:
            raise ValueError("Invalid AI evidence score")
        confidence = confidence_engine.calculate_final_confidence(
            symbol="BTCUSDT", direction="LONG",
            technical_analysis=analyses["BTCUSDT"], market_context=coin_context,
            memory_analysis={"memory_usable": False, "memory_score": None},
            ai_result=result)
        final_score = float(confidence.get("final_confidence", -1))
        if not __import__("math").isfinite(final_score) or not 0 <= final_score <= 100:
            raise ValueError("Invalid final confidence")
        if confidence.get("eligible") and (final_score < MINIMUM_SIGNAL_CONFIDENCE
                or confidence.get("evidence_gates", {}).get("passed") is not True):
            raise ValueError("Confidence safety gate violation")
        print(prefix + "AI available; evidence_score=" + str(round(score, 2)) +
              "; final_confidence=" + str(round(final_score, 2)) +
              "; eligible=" + str(bool(confidence.get("eligible"))) +
              "; decision=" + str(confidence.get("decision")), flush=True)
        print(prefix + "PASS (one real-market analysis; no database writes, sends or trades)", flush=True)
        return True
    except Exception as exc:
        # No exception detail: request exceptions could contain credentials.
        print(prefix + "FAIL (" + type(exc).__name__ + ")", flush=True)
        return False


# ============================================================
# TASK 6: CONTROLLED AUTOMATIC MARKET SCANNER (OPT-IN)
#
# Development-only scanner:
# - Public Bitget market data
# - BTCUSDT / ETHUSDT only for the first controlled rollout
# - LONG + SHORT analysis
# - Uses technical, market context, memory, AI (only when explicitly enabled),
#   confidence, selector and formatter stages
# - Stores every considered opportunity for unbiased learning
# - DOES NOT send Telegram messages
# - DOES NOT execute trades
#
# Enable with:
# SIGNALS2_CONTROLLED_SCANNER_ON_START=true
#
# Optional:
# SIGNALS2_CONTROLLED_SCANNER_CONTINUOUS=true
# SIGNALS2_CONTROLLED_SCANNER_INTERVAL_SECONDS=600
# ============================================================

def run_controlled_market_scanner():
    prefix = "CONTROLLED SCANNER: "
    required = (
        bitget_market, technical_analysis, market_context, memory_engine,
        pattern_memory, confidence_engine, signal_selector, telegram_formatter,
    )

    if not DEVELOPMENT_MODE:
        print(prefix + "BLOCKED (development mode required)", flush=True)
        return False
    if LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED:
        print(prefix + "BLOCKED (live scanning/Telegram flags must remain disabled)", flush=True)
        return False
    if any(module is None for module in required):
        print(prefix + "BLOCKED (required module unavailable)", flush=True)
        return False

    continuous = (
        os.environ.get("SIGNALS2_CONTROLLED_SCANNER_CONTINUOUS", "")
        .strip().lower() == "true"
    )
    try:
        interval = int(
            os.environ.get(
                "SIGNALS2_CONTROLLED_SCANNER_INTERVAL_SECONDS",
                str(SCAN_INTERVAL_SECONDS),
            )
        )
    except Exception:
        interval = SCAN_INTERVAL_SECONDS
    interval = max(300, interval)

    ai_enabled = (
        os.environ.get("SIGNALS2_AI_ENABLED", "").strip().lower() == "true"
    )
    if ai_enabled and ai_analyst is None:
        print(prefix + "BLOCKED (AI enabled but analyst unavailable)", flush=True)
        return False

    print(
        prefix + "START (" +
        ("continuous; aligned 5m close + 30s" if continuous else "one cycle") +
        "; dynamic Bitget USDT futures; Telegram " +
        ("ON" if runtime_telegram_sending_enabled() else "OFF") +
        "; no trades)",
        flush=True,
    )

    cycle = 0
    while True:
        cycle += 1
        scan_cycle_started = time.monotonic()
        print(prefix + "CYCLE " + str(cycle) + ": START", flush=True)
        connection = None
        redis_cycle_token = None
        redis_cycle_lock_acquired = False
        try:
            import math
            from datetime import timedelta

            # Re-check safety every cycle.
            if LIVE_SCANNING_ENABLED or TELEGRAM_SENDING_ENABLED:
                raise RuntimeError("Safety flags changed")

            frames = ("5m", "15m", "30m", "1H", "4H", "1D")

            # Discover the current Bitget USDT perpetual universe dynamically.
            # Use the exchange ticker snapshot only as a cheap liquidity prefilter;
            # the full six-timeframe analysis is still the source of signal evidence.
            tradeable = set(bitget_market.get_tradeable_symbols() or [])
            tickers = bitget_market.get_all_futures_tickers() or []
            if not tradeable or not tickers:
                raise RuntimeError("Bitget market universe unavailable")

            # Safety eligibility layer. Bitget's USDT futures universe can
            # contain non-standard/tokenized markets alongside ordinary crypto
            # perpetuals. Exclude known unwanted markets and allow the list to
            # be extended from Railway without changing code.
            default_excluded = {
                # Non-crypto / tokenized markets observed in Bitget's futures
                # universe during controlled Railway scans. Keep this fail-closed
                # list extensible through SIGNALS2_SCANNER_EXCLUDED_SYMBOLS.
                "SOXLUSDT",
                "SNDKUSDT",
                "XAUUSDT",
                "MSTRUSDT",
            }
            configured_excluded = {
                item.strip().upper()
                for item in os.environ.get(
                    "SIGNALS2_SCANNER_EXCLUDED_SYMBOLS", ""
                ).split(",")
                if item.strip()
            }
            excluded_symbols = default_excluded | configured_excluded

            # Important: the current Bitget contract data exposed to this bot
            # does not provide a field we have verified as a complete
            # crypto-vs-tokenized-asset classifier. Therefore this scanner
            # fails closed on known non-crypto symbols instead of guessing
            # from ticker names.
            ranked = []
            excluded_count = 0
            for ticker in tickers:
                if not isinstance(ticker, dict):
                    continue
                symbol = str(ticker.get("symbol") or "").upper().strip()
                if symbol not in tradeable or not symbol.endswith("USDT"):
                    continue
                if symbol in excluded_symbols:
                    excluded_count += 1
                    continue
                try:
                    # Bitget futures ticker payloads expose USDT turnover as
                    # usdtVolume on current API versions. Fall back safely to
                    # quoteVolume/turnover if present; malformed values rank last.
                    liquidity = float(
                        ticker.get("usdtVolume")
                        or ticker.get("quoteVolume")
                        or ticker.get("turnover")
                        or 0.0
                    )
                except Exception:
                    liquidity = 0.0
                if not math.isfinite(liquidity) or liquidity < 0:
                    liquidity = 0.0
                ranked.append((liquidity, symbol))

            ranked.sort(key=lambda item: (-item[0], item[1]))
            try:
                max_candidates = int(os.environ.get(
                    "SIGNALS2_SCANNER_MAX_CANDIDATES", "10"
                ))
            except Exception:
                max_candidates = 10
            max_candidates = max(2, min(max_candidates, 25))

            candidate_symbols = []
            for _, symbol in ranked:
                if symbol not in candidate_symbols:
                    candidate_symbols.append(symbol)
                if len(candidate_symbols) >= max_candidates:
                    break

            # BTC and ETH are always analysed because market_context requires
            # them as reference markets, even if they fall outside the top-N.
            analysis_symbols = list(candidate_symbols)
            for reference_symbol in ("BTCUSDT", "ETHUSDT"):
                if reference_symbol not in tradeable:
                    raise RuntimeError(reference_symbol + " is not tradeable")
                if reference_symbol not in analysis_symbols:
                    analysis_symbols.append(reference_symbol)

            print(
                prefix + "DISCOVERY universe=" + str(len(tradeable)) +
                "; eligible_tickers=" + str(len(ranked)) +
                "; excluded=" + str(excluded_count) +
                "; candidates=" + str(len(candidate_symbols)) +
                "; top=" + ",".join(candidate_symbols),
                flush=True,
            )

            analyses = {}
            candles_by_symbol = {}
            prices = {}
            candle_times = {}
            symbol_failures = 0
            opportunity_failures = 0

            # Stage 8.5: isolate market-data/analysis failures by symbol.
            # BTC/ETH remain mandatory reference markets; a failed reference
            # invalidates the whole snapshot and safely fails this cycle.
            # A failed non-reference candidate is skipped so the remaining
            # symbols can still be analysed.
            for symbol in analysis_symbols:
                try:
                    candles = bitget_market.get_multi_timeframe_candles(
                        symbol=symbol,
                        timeframes=frames,
                        limit=200,
                    )
                    counts = {frame: len(candles.get(frame, [])) for frame in frames}
                    if any(count < 55 for count in counts.values()):
                        raise ValueError("Insufficient closed candle history")

                    analysis = technical_analysis.analyze_symbol(
                        symbol=symbol,
                        multi_timeframe_candles=candles,
                    )
                    if not all(
                        analysis.get("timeframes", {}).get(frame, {}).get("valid")
                        for frame in frames
                    ):
                        raise ValueError("Invalid timeframe analysis")

                    last_5m = candles["5m"][-1]
                    price = float(last_5m["close"])
                    stamp = int(last_5m["timestamp"])
                    if not math.isfinite(price) or price <= 0:
                        raise ValueError("Invalid price")
                    if stamp <= 0 or stamp % 300000:
                        raise ValueError("Invalid five-minute candle timestamp")

                    analyses[symbol] = analysis
                    candles_by_symbol[symbol] = candles
                    prices[symbol] = price
                    candle_times[symbol] = stamp

                except Exception as symbol_exc:
                    if symbol in ("BTCUSDT", "ETHUSDT"):
                        raise RuntimeError(
                            "Required reference market failed: " + symbol +
                            " (" + type(symbol_exc).__name__ + ")"
                        ) from symbol_exc

                    symbol_failures += 1
                    print(
                        prefix + "SYMBOL SKIP " + symbol +
                        " (" + type(symbol_exc).__name__ + ")",
                        flush=True,
                    )

            # Remove failed non-reference symbols from this cycle only.
            candidate_symbols = [
                symbol for symbol in candidate_symbols
                if symbol in analyses
            ]

            reference_times = {
                candle_times.get("BTCUSDT"), candle_times.get("ETHUSDT")
            }
            if None in reference_times or len(reference_times) != 1:
                raise ValueError("BTC and ETH snapshots use different five-minute candles")

            # BTC/ETH define the canonical closed 5m snapshot. Candidates that
            # have not reached the same closed candle are skipped rather than
            # mixing market states from different times.
            reference_stamp = candle_times["BTCUSDT"]
            mismatched_symbols = [
                symbol for symbol in candidate_symbols
                if candle_times.get(symbol) != reference_stamp
            ]
            if mismatched_symbols:
                print(
                    prefix + "SNAPSHOT SKIP mismatched=" +
                    ",".join(mismatched_symbols),
                    flush=True,
                )
                candidate_symbols = [
                    symbol for symbol in candidate_symbols
                    if candle_times.get(symbol) == reference_stamp
                ]

            observed_at = datetime.fromtimestamp(
                (reference_stamp + 300000) / 1000,
                tz=timezone.utc,
            )

            # Stage 8.8B: Redis distributed cycle guard. The canonical BTC/ETH
            # closed 5m timestamp is the cycle identity. This prevents two bot
            # instances/restarts from processing the same market snapshot at
            # the same time. PostgreSQL duplicate checks remain the durable
            # second line of defence.
            redis_cycle_token = str(reference_stamp)
            if redis_scanner_cycle_done(redis_cycle_token):
                print(
                    prefix + "REDIS CYCLE SKIP token=" + redis_cycle_token +
                    " (already completed)",
                    flush=True,
                )
                scan_duration = round(time.monotonic() - scan_cycle_started, 3)
                update_health(
                    last_scan=_utc_health_timestamp(),
                    last_scan_duration_seconds=scan_duration,
                    last_error=None,
                    scanner_failures_consecutive=0,
                )
                print_health_heartbeat("scanner_redis_skip")
                watchdog_status("scanner_redis_skip")
                if connection is not None:
                    connection.close()
                    connection = None
                if not continuous:
                    return True
                now_ts = time.time()
                next_boundary = ((int(now_ts) // 300) + 1) * 300 + 30
                wait_seconds = max(1, int(next_boundary - now_ts))
                print(
                    prefix + "WAIT (" + str(wait_seconds) +
                    " seconds until next 5m boundary + 30s)",
                    flush=True,
                )
                time.sleep(wait_seconds)
                continue

            redis_cycle_lock_acquired = acquire_scanner_cycle_lock(redis_cycle_token)
            if not redis_cycle_lock_acquired:
                print(
                    prefix + "REDIS CYCLE SKIP token=" + redis_cycle_token +
                    " (lock held by another instance)",
                    flush=True,
                )
                scan_duration = round(time.monotonic() - scan_cycle_started, 3)
                update_health(
                    last_scan=_utc_health_timestamp(),
                    last_scan_duration_seconds=scan_duration,
                    last_error=None,
                    scanner_failures_consecutive=0,
                )
                print_health_heartbeat("scanner_redis_lock_skip")
                watchdog_status("scanner_redis_lock_skip")
                if not continuous:
                    return True
                now_ts = time.time()
                next_boundary = ((int(now_ts) // 300) + 1) * 300 + 30
                wait_seconds = max(1, int(next_boundary - now_ts))
                print(
                    prefix + "WAIT (" + str(wait_seconds) +
                    " seconds until next 5m boundary + 30s)",
                    flush=True,
                )
                time.sleep(wait_seconds)
                continue

            print(
                prefix + "REDIS CYCLE LOCK ACQUIRED token=" + redis_cycle_token,
                flush=True,
            )

            full_context = market_context.build_market_context(
                btc_analysis=analyses["BTCUSDT"],
                eth_analysis=analyses["ETHUSDT"],
                all_symbol_analyses=list(analyses.values()),
            )

            try:
                log_market_selection_stage13(tickers, analyses, candidate_symbols, observed_at)
            except Exception as shadow_exc:
                print("MARKET SELECTION: FAIL " + type(shadow_exc).__name__, flush=True)

            connection = memory_engine.connect()

            # Do not duplicate any candidate already stored for this closed
            # five-minute snapshot. Query placeholders are generated only for
            # the bounded internal candidate list; symbol values stay parameterized.
            existing = set()
            if candidate_symbols:
                placeholders = ",".join(["%s"] * len(candidate_symbols))
                query = (
                    "SELECT symbol, direction "
                    "FROM signals2_opportunities "
                    "WHERE symbol IN (" + placeholders + ") "
                    "AND created_at >= %s AND created_at < %s"
                )
                params = tuple(candidate_symbols) + (
                    observed_at,
                    observed_at + timedelta(minutes=5),
                )
                with connection.cursor() as cursor:
                    cursor.execute(query, params)
                    existing = {
                        (str(row[0]), str(row[1]))
                        for row in cursor.fetchall()
                    }

            opportunities = []
            skipped_existing = 0

            # Stage 8.3: build every opportunity without AI first. This gives
            # every direction the same cheap technical/market/memory pre-score
            # before any OpenAI request is spent.
            for symbol in candidate_symbols:
                for direction in ("LONG", "SHORT"):
                    if (symbol, direction) in existing:
                        skipped_existing += 1
                        continue

                    try:
                        coin_context = market_context.build_coin_market_context(
                            coin_analysis=analyses[symbol],
                            btc_analysis=analyses["BTCUSDT"],
                            market_context=full_context,
                            direction=direction,
                        )

                        opportunity = analyse_opportunity(
                            symbol=symbol,
                            direction=direction,
                            current_price=prices[symbol],
                            multi_timeframe_candles=candles_by_symbol[symbol],
                            full_market_context=coin_context,
                            database_connection=connection,
                            observed_at=observed_at,
                            use_ai=False,
                        )

                        confidence = opportunity.get("confidence_result") or {}
                        preliminary_score = float(confidence.get("final_confidence"))
                        if (
                            not math.isfinite(preliminary_score)
                            or not 0 <= preliminary_score <= 100
                        ):
                            raise ValueError("Invalid preliminary confidence score")

                        opportunity["pre_ai_confidence"] = round(preliminary_score, 2)
                        opportunity["ai_result"] = {
                            "available": False,
                            "ai_score": None,
                            "reason": "Below AI pre-screen threshold",
                        }
                        opportunities.append(opportunity)

                    except Exception as opportunity_exc:
                        opportunity_failures += 1
                        print(
                            prefix + "OPPORTUNITY SKIP " + symbol + " " +
                            direction + " (" +
                            type(opportunity_exc).__name__ + ")",
                            flush=True,
                        )
                        continue

            # Rank all qualifying opportunities before making any AI request.
            # This replaces the old first-qualifying behaviour: AI is now spent
            # only on the strongest preliminary opportunities in this scan.
            ai_ranked = []
            if ai_enabled:
                ai_ranked = sorted(
                    [
                        opportunity for opportunity in opportunities
                        if float(opportunity.get("pre_ai_confidence", 0.0))
                        >= AI_PRE_SCREEN_THRESHOLD
                    ],
                    key=lambda opportunity: (
                        -float(opportunity.get("pre_ai_confidence", 0.0)),
                        str(opportunity.get("symbol", "")),
                        str(opportunity.get("direction", "")),
                    ),
                )

            ai_targets = ai_ranked[:AI_MAX_CALLS_PER_SCAN]
            ai_target_ids = {id(opportunity) for opportunity in ai_targets}

            for rank, opportunity in enumerate(ai_targets, start=1):
                opportunity["ai_rank"] = rank
                opportunity = run_ai_stage(opportunity)
                opportunity = run_confidence_stage(opportunity)

            for opportunity in opportunities:
                if (
                    ai_enabled
                    and float(opportunity.get("pre_ai_confidence", 0.0))
                    >= AI_PRE_SCREEN_THRESHOLD
                    and id(opportunity) not in ai_target_ids
                ):
                    opportunity["ai_result"] = {
                        "available": False,
                        "ai_score": None,
                        "reason": "Outside top ranked AI slots",
                    }
                    opportunity = run_confidence_stage(opportunity)

                confidence = opportunity.get("confidence_result") or {}
                score = float(confidence.get("final_confidence"))
                if not math.isfinite(score) or not 0 <= score <= 100:
                    raise ValueError("Invalid confidence score")
                if confidence.get("eligible") and (
                    score < MINIMUM_SIGNAL_CONFIDENCE
                    or (confidence.get("evidence_gates") or {}).get("passed") is not True
                ):
                    raise ValueError("Confidence eligibility gate violation")

                ai_result = opportunity.get("ai_result") or {}
                ai_available = bool(ai_result.get("available"))
                raw_reason = (
                    ai_result.get("reasoning_summary")
                    or ai_result.get("reason")
                    or ai_result.get("error_type")
                    or "unavailable"
                )
                ai_reason = "" if ai_available else (
                    "; ai_reason=" +
                    str(raw_reason).replace("\n", " ").replace("\r", " ")[:160]
                )
                ai_rank_text = (
                    "; ai_rank=" + str(opportunity.get("ai_rank"))
                    if opportunity.get("ai_rank") is not None else ""
                )

                print(
                    prefix + str(opportunity.get("symbol")) + " " +
                    str(opportunity.get("direction")) +
                    "; pre_ai_confidence=" +
                    str(opportunity.get("pre_ai_confidence")) +
                    "; confidence=" + str(round(score, 2)) +
                    "; memory_usable=" +
                    str(bool((opportunity.get("memory_analysis") or {}).get("memory_usable"))) +
                    "; ai_available=" + str(ai_available) +
                    ai_rank_text +
                    ai_reason,
                    flush=True,
                )

            if any(
                bool((opportunity.get("ai_result") or {}).get("available"))
                for opportunity in opportunities
            ):
                update_health(last_ai_success=_utc_health_timestamp())

            if ai_enabled:
                ranked_summary = ", ".join(
                    str(opportunity.get("symbol")) + " " +
                    str(opportunity.get("direction")) + "=" +
                    str(opportunity.get("pre_ai_confidence"))
                    for opportunity in ai_targets
                ) or "none"
                print(
                    prefix + "AI RANKING threshold=" +
                    str(AI_PRE_SCREEN_THRESHOLD) +
                    "; qualifying=" + str(len(ai_ranked)) +
                    "; max_calls=" + str(AI_MAX_CALLS_PER_SCAN) +
                    "; request_slots_used=" + str(len(ai_targets)) +
                    "; targets=" + ranked_summary,
                    flush=True,
                )

            if not opportunities:
                scan_duration = round(time.monotonic() - scan_cycle_started, 3)
                update_health(
                    last_scan=_utc_health_timestamp(),
                    last_scan_duration_seconds=scan_duration,
                    last_error=None,
                    scanner_failures_consecutive=0,
                )
                print_health_heartbeat("scanner_skip")
                watchdog_status("scanner_skip")
                print(
                    prefix + "CYCLE " + str(cycle) +
                    ": SKIPPED (this closed candle already stored)",
                    flush=True,
                )
            else:
                batch = process_analysis_batch(
                    opportunities,
                    recent_signal_times={},
                )
                selection = batch.get("selection") or {}
                selected = selection.get("selected") or []
                formatted = batch.get("formatted_signals") or []

                stored = store_analysis_batch(
                    batch,
                    database_connection=connection,
                )
                if not stored.get("stored") or stored.get("count") != len(opportunities):
                    raise RuntimeError("Scanner memory storage incomplete")
                update_health(last_db_write=_utc_health_timestamp())

                for candidate in selected:
                    confidence = candidate.get("confidence_result") or {}
                    if (
                        float(confidence.get("final_confidence", 0)) < MINIMUM_SIGNAL_CONFIDENCE
                        or confidence.get("eligible") is not True
                        or confidence.get("decision") != "ELIGIBLE"
                        or (confidence.get("evidence_gates") or {}).get("passed") is not True
                        or candidate.get("selector_status") != "SELECTED"
                    ):
                        raise RuntimeError("Selected candidate violated approval gates")

                # store_analysis_batch returns IDs in the same order as the complete
                # opportunities list. Map only selected objects to their durable IDs.
                opportunity_id_by_object = {
                    id(opportunity): record_id
                    for opportunity, record_id in zip(
                        opportunities,
                        stored.get("opportunity_ids") or [],
                    )
                }
                selected_record_ids = [
                    opportunity_id_by_object.get(id(candidate))
                    for candidate in selected
                ]
                if selected and any(not record_id for record_id in selected_record_ids):
                    raise RuntimeError("Selected opportunity ID mapping failed")

                telegram_result = {
                    "sent": 0,
                    "attempted": 0,
                    "reason": "Runtime Telegram sending disabled.",
                }
                if runtime_telegram_sending_enabled() and selected:
                    telegram_result = send_formatted_signals(
                        formatted_signals=formatted,
                        selected_opportunities=selected,
                        opportunity_ids=selected_record_ids,
                        database_connection=connection,
                    )

                if int(telegram_result.get("sent", 0) or 0) > 0:
                    update_health(last_telegram_success=_utc_health_timestamp())

                scan_duration = round(time.monotonic() - scan_cycle_started, 3)
                update_health(
                    last_scan=_utc_health_timestamp(),
                    last_scan_duration_seconds=scan_duration,
                    last_error=None,
                    scanner_failures_consecutive=0,
                )
                print_health_heartbeat("scanner")
                watchdog_status("scanner")

                print(
                    prefix + "CYCLE " + str(cycle) +
                    ": PASS (analysed=" + str(len(opportunities)) +
                    "; existing_skipped=" + str(skipped_existing) +
                    "; selected=" + str(len(selected)) +
                    "; formatted=" + str(len(formatted)) +
                    "; stored=" + str(stored.get("count")) +
                    "; symbol_failures=" + str(symbol_failures) +
                    "; opportunity_failures=" + str(opportunity_failures) +
                    "; sent=" + str(telegram_result.get("sent", 0)) +
                    "; trades=0)",
                    flush=True,
                )

            if redis_cycle_lock_acquired and redis_cycle_token is not None:
                mark_scanner_cycle_done(redis_cycle_token)
                release_scanner_cycle_lock(redis_cycle_token)
                redis_cycle_lock_acquired = False
                print(
                    prefix + "REDIS CYCLE COMPLETE token=" + redis_cycle_token,
                    flush=True,
                )

            if connection is not None:
                connection.close()
                connection = None

        except Exception as exc:
            if connection is not None:
                try:
                    connection.rollback()
                except Exception:
                    pass
                try:
                    connection.close()
                except Exception:
                    pass
                connection = None

            detail = str(exc).replace("\n", " ").replace("\r", " ")[:400]
            for secret_name in (
                "SIGNALS2_DATABASE_URL", "DATABASE_URL",
                "BITGET_API_KEY", "BITGET_SECRET_KEY",
                "BITGET_PASSPHRASE", "OPENAI_API_KEY",
                "SIGNALS2_TELEGRAM_BOT_TOKEN",
            ):
                secret_value = os.environ.get(secret_name)
                if secret_value:
                    detail = detail.replace(secret_value, "[REDACTED]")

            scan_duration = round(time.monotonic() - scan_cycle_started, 3)
            with _health_lock:
                _health_state["scanner_failures_consecutive"] += 1
            update_health(
                last_scan=_utc_health_timestamp(),
                last_scan_duration_seconds=scan_duration,
                last_error="scanner:" + type(exc).__name__,
            )
            print_health_heartbeat("scanner_failure")
            watchdog_status("scanner_failure")

            print(
                prefix + "CYCLE " + str(cycle) + ": FAIL (" +
                type(exc).__name__ + "): " + detail,
                flush=True,
            )

        if not continuous:
            print(
                prefix + "STOPPED (one controlled cycle completed; no sends or trades)",
                flush=True,
            )
            return True

        # Continuous development scanning is aligned to the next closed
        # five-minute candle plus a 30-second settlement buffer. This avoids
        # drifting away from candle boundaries after each scan.
        now_ts = time.time()
        next_boundary = ((int(now_ts) // 300) + 1) * 300 + 30
        wait_seconds = max(1, int(next_boundary - now_ts))
        print(
            prefix + "WAIT (" + str(wait_seconds) +
            " seconds until next 5m boundary + 30s)",
            flush=True,
        )
        time.sleep(wait_seconds)


def run_historical_audit_dec2026():
    """Read-only snapshot; no market, AI, Telegram or execution calls."""
    import json
    import psycopg2
    prefix = 'HISTORICAL AUDIT: '
    def emit(label, value):
        print(prefix + label + ' ' + json.dumps(value, default=str, separators=(',', ':')), flush=True)
    conn = None
    try:
        url = os.environ.get('SIGNALS2_DATABASE_URL', '').strip()
        if not url:
            raise RuntimeError('Missing database configuration')
        conn = psycopg2.connect(url, connect_timeout=10)
        conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '45s'")
            cur.execute("SET LOCAL lock_timeout = '3s'")
            def query(label, sql):
                cur.execute(sql)
                names = [d[0] for d in cur.description]
                emit(label, [dict(zip(names, row)) for row in cur.fetchall()])
            emit('START', 'read-only snapshot; returns are hypothetical, not executed trades')
            query('INVENTORY', '''SELECT count(*) opportunities, min(o.created_at) first_seen,
                max(o.created_at) last_seen, count(x.opportunity_id) linked,
                count(*) FILTER (WHERE x.outcome_complete) completed,
                count(*) FILTER (WHERE x.opportunity_id IS NULL) missing_outcome,
                count(*) FILTER (WHERE NOT x.outcome_complete AND o.created_at < now()-interval '26 hours') overdue,
                count(*) FILTER (WHERE x.outcome_complete AND x.return_24h_pct IS NULL) complete_missing_return,
                count(*) FILTER (WHERE o.signal_sent) sent
                FROM signals2_opportunities o LEFT JOIN signals2_outcomes x USING(opportunity_id)''')
            base = ''' FROM signals2_opportunities o JOIN signals2_outcomes x USING(opportunity_id)
                WHERE x.outcome_complete AND o.symbol NOT LIKE 'SIGNALS2%' AND o.direction IN ('LONG','SHORT')
                AND o.created_at <= now()-interval '24 hours' AND x.return_24h_pct IS NOT NULL '''
            # Cost assumption is illustrative only; percentage points, not actual fees.
            metrics = '''count(*) n, count(DISTINCT o.symbol) symbols,
                round(avg(x.return_24h_pct)::numeric,5) gross_mean_pct,
                round(avg(x.return_24h_pct-0.12)::numeric,5) net_mean_pct_assumed,
                round(100*avg((x.return_24h_pct>0.12)::int),2) net_positive_pct,
                round((sum(greatest(x.return_24h_pct-0.12,0))/nullif(sum(greatest(0.12-x.return_24h_pct,0)),0))::numeric,4) net_profit_factor,
                round(avg(x.max_favorable_excursion_pct)::numeric,5) mean_mfe,
                round(avg(x.max_adverse_excursion_pct)::numeric,5) mean_mae'''
            query('ALL', 'SELECT '+metrics+base)
            band = "CASE WHEN o.final_confidence IS NULL THEN 'missing' WHEN o.final_confidence<40 THEN '<40' WHEN o.final_confidence<50 THEN '40-49' WHEN o.final_confidence<60 THEN '50-59' WHEN o.final_confidence<65 THEN '60-64' WHEN o.final_confidence<70 THEN '65-69' WHEN o.final_confidence<75 THEN '70-74' WHEN o.final_confidence<80 THEN '75-79' ELSE '80+' END"
            query('CONFIDENCE', 'SELECT '+band+' band, '+metrics+base+' GROUP BY 1 ORDER BY 1')
            query('DIRECTION', 'SELECT o.direction, '+metrics+base+' GROUP BY 1 ORDER BY 1')
            query('WEEKLY', "SELECT date_trunc('week',o.created_at AT TIME ZONE 'UTC') week_utc, "+metrics+base+' GROUP BY 1 ORDER BY 1')
            query('RECENT_HOLDOUT_BANDS', 'SELECT '+band+' band, '+metrics+base+" AND o.created_at >= now()-interval '8 days' GROUP BY 1 ORDER BY 1")
            query('SYMBOL_TOP30', 'SELECT o.symbol, '+metrics+base+' GROUP BY 1 ORDER BY count(*) DESC, o.symbol LIMIT 30')
            query('AI', "SELECT coalesce(o.ai_analysis->>'available','missing') ai_available, "+metrics+base+' GROUP BY 1 ORDER BY 1')
            query('VERSIONS', 'SELECT o.model_version,o.strategy_version,o.memory_schema_version, '+metrics+base+' GROUP BY 1,2,3 ORDER BY count(*) DESC LIMIT 30')
            query('REJECTIONS', 'SELECT o.decision,left(o.rejection_reason,180) reason,count(*) n FROM signals2_opportunities o GROUP BY 1,2 ORDER BY count(*) DESC LIMIT 15')
            for horizon in ('30s','1m','5m','10m','30m','1h','4h','12h','24h'):
                field = 'x.return_'+horizon+'_pct'
                query('HORIZON_'+horizon, 'SELECT count('+field+') n, round(avg('+field+')::numeric,5) gross_mean_pct, round(avg('+field+'-0.12)::numeric,5) net_mean_pct_assumed, round(100*avg(('+field+'>0.12)::int),2) net_positive_pct'+base)
            emit('COMPLETE', 'no writes; no sends; no trades; overlapping observations; 0.12 percentage-point assumed round-trip cost; no TP/SL ordering inferred')
    except Exception as exc:
        emit('FAIL', {'type': type(exc).__name__, 'sqlstate': getattr(exc, 'pgcode', None)})
    finally:
        if conn is not None:
            conn.close()


def run_adaptive_research_dec2026():
    """Fixed-rule exploratory research; never used for live decisions."""
    import json
    import psycopg2
    conn = None
    def emit(label, data):
        print('ADAPTIVE RESEARCH: '+label+' '+json.dumps(data, default=str, separators=(',', ':')), flush=True)
    try:
        conn = psycopg2.connect(os.environ['SIGNALS2_DATABASE_URL'], connect_timeout=10)
        conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '90s'")
            cur.execute("SET LOCAL lock_timeout = '3s'")
            emit('START', 'development-ranked regime research; no writes or trades')
            def query(label, sql):
                cur.execute(sql)
                names = [d[0] for d in cur.description]
                emit(label, [dict(zip(names, row)) for row in cur.fetchall()])
            keys = {'rsi':'5m_rsi','macd':'5m_macd_hist','mom':'5m_momentum_3','vol':'5m_volume_ratio','atr':'5m_atr_pct'}
            # JSON numeric type guard prevents malformed historical features from aborting casts.
            features = ','.join("CASE WHEN jsonb_typeof(o.technical_features->'%s')='number' THEN (o.technical_features->>'%s')::double precision END AS %s" % (key,key,alias) for alias,key in keys.items())
            base = '''WITH raw AS MATERIALIZED (SELECT o.created_at,o.symbol,o.direction,
                CASE WHEN o.direction='LONG' THEN 1 ELSE -1 END s,
                CASE WHEN o.created_at < '2026-11-18 00:00+00' THEN 'development'
                     WHEN o.created_at < '2026-11-25 00:00+00' THEN 'validation' ELSE 'recent' END period,
                o.technical_features->>'5m_trend' trend, '''+features+''',
                x.return_1m_pct r1,x.return_5m_pct r5,x.return_10m_pct r10,x.return_30m_pct r30,x.return_1h_pct r60
                FROM signals2_opportunities o JOIN signals2_outcomes x USING(opportunity_id)
                WHERE x.outcome_complete AND o.direction IN ('LONG','SHORT')
                AND o.strategy_version='SIGNALS2_SCANNER_MEMORY_AI_V1'
                AND o.created_at < '2026-12-01 00:00+00'
                AND NOT (o.created_at >= '2026-11-17 23:00+00' AND o.created_at < '2026-11-18 00:00+00')
                AND NOT (o.created_at >= '2026-11-24 23:00+00' AND o.created_at < '2026-11-25 00:00+00'))'''
            # Explicit crypto allowlist: other instruments remain unclassified, not assumed crypto.
            base += """ , crypto AS MATERIALIZED (SELECT *, CASE WHEN atr<0.15 THEN 'low' WHEN atr<0.4 THEN 'medium' ELSE 'high' END volatility,
                CASE WHEN extract(hour FROM created_at AT TIME ZONE 'UTC')<8 THEN '00-08' WHEN extract(hour FROM created_at AT TIME ZONE 'UTC')<16 THEN '08-16' ELSE '16-24' END utc_session
                FROM raw WHERE symbol IN ('BTCUSDT','ETHUSDT','SOLUSDT','XRPUSDT','BNBUSDT','DOGEUSDT','ADAUSDT','AVAXUSDT','LINKUSDT','LTCUSDT','BCHUSDT','DOTUSDT','TRXUSDT','ZECUSDT','SUIUSDT','TONUSDT','NEARUSDT','APTUSDT','UNIUSDT','AAVEUSDT')
                AND rsi BETWEEN 0 AND 100 AND atr>=0 AND vol>=0 AND trend IN ('STRONG_BEARISH','BEARISH','NEUTRAL','BULLISH','STRONG_BULLISH'))"""
            query('UNIVERSE',base+" SELECT period,symbol,count(*) n FROM raw GROUP BY period,symbol ORDER BY period,symbol")
            query('COVERAGE',base+" SELECT period,count(*) n,count(DISTINCT symbol) symbols FROM crypto GROUP BY period ORDER BY period")
            rules = """ , scored AS (SELECT period,direction,symbol,created_at,trend,volatility,utc_session,rule,horizon,ret
                FROM crypto CROSS JOIN LATERAL (VALUES
                ('baseline',true),('momentum',s*mom>0),('reversal',s*mom<0),('macd',s*macd>0),
                ('momentum_macd',s*mom>0 AND s*macd>0),
                ('rsi_reverse',(s=1 AND rsi<30) OR (s=-1 AND rsi>70)),
                ('volume_macd',vol>=1.5 AND s*macd>0),
                ('combined',vol>=1.2 AND s*mom>0 AND s*macd>0 AND ((s=1 AND rsi BETWEEN 52 AND 68) OR (s=-1 AND rsi BETWEEN 32 AND 48)))
                ) rules(rule,passes) CROSS JOIN LATERAL (VALUES ('5m',r5),('10m',r10),('30m',r30),('60m',r60)) horizons(horizon,ret)
                WHERE passes AND ret IS NOT NULL AND abs(ret)<=100),
                agg AS MATERIALIZED (SELECT period,direction,rule,horizon,trend,
                CASE WHEN grouping(volatility)=0 THEN 'volatility:'||volatility WHEN grouping(symbol)=0 THEN 'symbol:'||symbol WHEN grouping(utc_session)=0 THEN 'session:'||utc_session ELSE 'all' END segment,
                count(*) n,count(DISTINCT symbol) symbols,count(DISTINCT (created_at AT TIME ZONE 'UTC')::date) days,
                round(avg(ret-0.12)::numeric,5) net12,round(avg(ret-0.25)::numeric,5) net25,
                round(100*avg((ret>0.12)::int),2) positive12,
                round((sum(greatest(ret-0.25,0))/nullif(sum(greatest(0.25-ret,0)),0))::numeric,4) pf25
                FROM scored GROUP BY period,direction,rule,horizon,trend,GROUPING SETS ((),(volatility),(symbol),(utc_session))),
                ranked AS (SELECT *,row_number() OVER (PARTITION BY direction ORDER BY net25 DESC,rule,horizon,trend,segment) rank FROM agg
                WHERE period='development' AND n>=200 AND days>=14 AND (symbols>=3 OR segment LIKE 'symbol:%')),
                chosen AS (SELECT direction,rule,horizon,trend,segment FROM ranked WHERE rank<=12)
                SELECT a.* FROM agg a JOIN chosen c USING(direction,rule,horizon,trend,segment) ORDER BY direction,rule,horizon,trend,segment,period"""
            query('RESULTS',base+rules)
            emit('COMPLETE','exploratory only; explicit crypto allowlist; returns outside +/-100 percent excluded; overlapping samples; development-ranked; historical validation not fresh; no execution simulation')
    except Exception as exc:
        emit('FAIL', {'type':type(exc).__name__,'sqlstate':getattr(exc,'pgcode',None)})
    finally:
        if conn is not None:
            conn.close()


def run_execution_research_dec2026():
    """Read-only checkpoint replay, not an intrabar execution backtest."""
    import json
    import math
    import psycopg2
    from datetime import timedelta
    conn = None
    def emit(label, data):
        print('EXECUTION RESEARCH: '+label+' '+json.dumps(data, default=str, separators=(',', ':')), flush=True)
    try:
        emit('START', 'two frozen Stage 10 candidates; checkpoint-only replay; no writes or trades')
        conn = psycopg2.connect(os.environ['SIGNALS2_DATABASE_URL'], connect_timeout=10)
        conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '90s'")
            cur.execute("SET LOCAL lock_timeout = '3s'")
            cur.execute('''WITH raw AS (SELECT o.opportunity_id,o.created_at,o.symbol,
                CASE WHEN o.created_at < '2026-11-18 00:00+00' THEN 'development'
                     WHEN o.created_at < '2026-11-25 00:00+00' THEN 'validation' ELSE 'recent' END period,
                o.technical_features->>'5m_trend' trend,
                CASE WHEN jsonb_typeof(o.technical_features->'5m_rsi')='number' THEN (o.technical_features->>'5m_rsi')::double precision END rsi,
                CASE WHEN jsonb_typeof(o.technical_features->'5m_macd_hist')='number' THEN (o.technical_features->>'5m_macd_hist')::double precision END macd,
                CASE WHEN jsonb_typeof(o.technical_features->'5m_momentum_3')='number' THEN (o.technical_features->>'5m_momentum_3')::double precision END mom,
                CASE WHEN jsonb_typeof(o.technical_features->'5m_volume_ratio')='number' THEN (o.technical_features->>'5m_volume_ratio')::double precision END vol,
                CASE WHEN jsonb_typeof(o.technical_features->'5m_atr_pct')='number' THEN (o.technical_features->>'5m_atr_pct')::double precision END atr,
                x.return_1m_pct,x.return_5m_pct,x.return_10m_pct,x.return_30m_pct,x.return_1h_pct
                FROM signals2_opportunities o JOIN signals2_outcomes x USING(opportunity_id)
                WHERE x.outcome_complete AND o.direction='SHORT'
                AND o.strategy_version='SIGNALS2_SCANNER_MEMORY_AI_V1'
                AND o.symbol IN ('BTCUSDT','ETHUSDT','SOLUSDT','XRPUSDT','BNBUSDT','DOGEUSDT','ADAUSDT','AVAXUSDT','LINKUSDT','LTCUSDT','BCHUSDT','DOTUSDT','TRXUSDT','ZECUSDT','SUIUSDT','TONUSDT','NEARUSDT','APTUSDT','UNIUSDT','AAVEUSDT')
                AND extract(hour FROM o.created_at AT TIME ZONE 'UTC')>=8 AND extract(hour FROM o.created_at AT TIME ZONE 'UTC')<16
                AND o.created_at < '2026-12-01 00:00+00')
                SELECT period,CASE WHEN trend='BULLISH' THEN 'rsi_reverse' ELSE 'combined' END rule,
                created_at,symbol,return_1m_pct,return_5m_pct,return_10m_pct,return_30m_pct,return_1h_pct
                FROM raw WHERE atr>=0 AND vol>=0 AND rsi BETWEEN 0 AND 100 AND
                ((trend='BULLISH' AND rsi>70) OR (trend='BEARISH' AND vol>=1.2 AND mom<0 AND macd<0 AND rsi BETWEEN 32 AND 48))
                ORDER BY created_at,symbol,opportunity_id''')
            rows = cur.fetchall()
        conn.close()
        conn = None
        groups = {}
        missing = 0
        for period,rule,ts,symbol,*returns in rows:
            if any(v is None or not math.isfinite(float(v)) or abs(float(v))>=100 for v in returns):
                missing += 1
                continue
            groups.setdefault((period,rule),[]).append((ts,symbol,[float(v) for v in returns]))
        emit('COVERAGE', {'matched':len(rows),'excluded_invalid_or_missing':missing,'groups':[{'period':p,'rule':r,'n':len(v)} for (p,r),v in sorted(groups.items())]})
        for (period,rule), candidates in sorted(groups.items()):
            results = []
            for delay in (0,1):
                for horizon in (10,30,60):
                    for tp,sl in ((None,None),(0.5,0.3),(1.0,0.5)):
                        for cost in (0.12,0.25):
                            free_at = None
                            pnl = []
                            exits = {'target':0,'stop':0,'time':0}
                            for ts,symbol,rr in candidates:
                                if free_at is not None and ts < free_at:
                                    continue
                                entry = rr[0] if delay else 0.0
                                # SHORT return is 100*(entry_price-future_price)/entry_price.
                                # Rebase to delayed checkpoint price, not original price.
                                for minute,ret in zip((1,5,10,30,60),rr):
                                    if minute<=delay or minute>horizon:
                                        continue
                                    gross = (ret-entry)/(1-entry/100)
                                    reason = 'target' if tp is not None and gross>=tp else 'stop' if sl is not None and gross<=-sl else 'time' if minute==horizon else None
                                    if reason is not None:
                                        pnl.append(gross-cost)
                                        exits[reason]+=1
                                        # Stored closes can be up to 60s late; reserve extra minute.
                                        free_at=ts+timedelta(minutes=minute+1)
                                        break
                            equity=peak=drawdown=0.0
                            streak=worst=0
                            for ret in pnl:
                                equity+=ret
                                peak=max(peak,equity)
                                drawdown=max(drawdown,peak-equity)
                                streak=streak+1 if ret<0 else 0
                                worst=max(worst,streak)
                            wins=[v for v in pnl if v>0]
                            losses=[v for v in pnl if v<0]
                            n=len(pnl)
                            results.append(dict(delay_checkpoint_min=delay,horizon=horizon,tp=tp,sl=sl,cost=cost,n=n,net=round(sum(pnl)/n,5) if n else None,pf=round(sum(wins)/-sum(losses),4) if losses else None,positive=round(100*len(wins)/n,2) if n else None,drawdown_fixed_notional_pct=round(drawdown,4),loss_streak=worst,mean_winner_usdt_at_500=round(5*sum(wins)/len(wins),4) if wins else None,exits=exits))
            emit('RESULTS', {'period':period,'rule':rule,'results':results})
        emit('COMPLETE','checkpoint exits only; one position globally per candidate/config; fixed notional; no intrabar TP/SL, actual fills or fresh holdout; no writes or trades')
    except Exception as exc:
        emit('FAIL', {'type':type(exc).__name__,'sqlstate':getattr(exc,'pgcode',None)})
    finally:
        if conn is not None:
            conn.close()


def log_market_selection_stage13(tickers, analyses, candidate_symbols, observed_at):
    """Shadow diagnostics only; never changes candidate selection or execution."""
    import json
    import math
    crypto = set("BTC ETH SOL XRP BNB DOGE ADA AVAX LINK LTC BCH DOT TRX ZEC SUI TON NEAR APT UNI AAVE".split())
    def number(value):
        try:
            v = float(value)
            return v if math.isfinite(v) else None
        except (TypeError, ValueError, OverflowError):
            return None
    snapshots = {str(t.get('symbol','')).upper(): t for t in tickers if isinstance(t, dict)}
    rows = []
    for symbol in candidate_symbols:
        t = snapshots.get(symbol, {})
        frame = analyses[symbol].get('timeframes', {}).get('5m', {})
        atr = number(frame.get('atr_pct'))
        rsi = number(frame.get('rsi'))
        trend = (frame.get('trend') or {}).get('trend')
        bid, ask = number(t.get('bidPr')), number(t.get('askPr'))
        spread = 100*(ask-bid)/((ask+bid)/2) if bid is not None and ask is not None and 0 < bid <= ask else None
        turnover = number(t.get('usdtVolume'))
        reasons = []
        if symbol not in {c+'USDT' for c in crypto}: reasons.append('outside_research_allowlist')
        if atr is None or atr < 0.4: reasons.append('atr_below_threshold_or_missing')
        if spread is None or spread > 0.05: reasons.append('spread_wide_or_missing')
        if turnover is None or turnover < 10000000: reasons.append('turnover_low_or_missing')
        # ATR is a movement proxy, not a forecast of profit or executable return.
        movement_proxy = atr-0.25 if atr is not None else None
        rows.append(dict(symbol=symbol, atr_pct=atr, rsi=rsi, trend=trend,
                         spread_pct=spread, turnover_usdt=turnover,
                         atr_minus_assumed_cost_pct=movement_proxy,
                         shadow_eligible=not reasons, reasons=reasons))
    rows.sort(key=lambda r: (not r['shadow_eligible'], -(r['atr_minus_assumed_cost_pct'] if r['atr_minus_assumed_cost_pct'] is not None else -1e9), r['symbol']))
    print('MARKET SELECTION: SHADOW '+json.dumps(dict(observed_at=str(observed_at),
          ticker_snapshot='before candle analysis; not execution-time quote',
          eligible=sum(r['shadow_eligible'] for r in rows), rows=rows), separators=(',', ':')), flush=True)


def run_advanced_validation_dec2026():
    """Frozen checkpoint candidate; read-only, no execution or signal decisions."""
    import math
    import json
    import psycopg2
    from datetime import timedelta
    from collections import defaultdict
    conn = None
    def emit(label, data):
        print('ADVANCED VALIDATION: '+label+' '+json.dumps(data, default=str, separators=(',', ':')), flush=True)
    def replay(rows, cost, stop=None):
        free_at = None
        trades = []
        for ts,symbol,rsi,atr,vol,rr in rows:
            if free_at is not None and ts < free_at:
                continue
            entry = rr[0]
            for minute,ret in zip((5,10,30,60),rr[1:]):
                gross = (ret-entry)/(1-entry/100)
                if minute == 60 or (stop is not None and gross <= -stop):
                    trades.append((ts,symbol,gross-cost))
                    free_at = ts+timedelta(minutes=minute+1)
                    break
        return trades
    def stats(trades):
        vals = [t[2] for t in trades]
        wins = [v for v in vals if v>0]; losses = [v for v in vals if v<0]
        n = len(vals); equity=peak=dd=0.0; streak=worst=0
        for v in vals:
            equity+=v; peak=max(peak,equity); dd=max(dd,peak-equity)
            streak=streak+1 if v<0 else 0; worst=max(worst,streak)
        days = len({t[0].date() for t in trades})
        return dict(n=n,net_pct=round(sum(vals)/n,6) if n else None,
            profit_usdt_500=round(5*sum(vals),4),pf=round(sum(wins)/-sum(losses),4) if losses else None,
            win_pct=round(100*len(wins)/n,2) if n else None,
            mean_win_usdt=round(5*sum(wins)/len(wins),4) if wins else None,
            mean_loss_usdt=round(5*sum(losses)/len(losses),4) if losses else None,
            drawdown_usdt_500=round(5*dd,4),loss_streak=worst,active_days=days,
            trades_per_active_day=round(n/days,3) if days else None,
            net_without_top3_usdt=round(5*(sum(vals)-sum(sorted(wins,reverse=True)[:3])),4),
            best_trade_usdt=round(5*max(vals),4) if n else None)
    try:
        emit('START', {'forward_cutoff_utc':'2026-12-02 03:15:00','frozen':'SHORT RSI>70 BULLISH 08-16 UTC; 1m checkpoint entry; 60m checkpoint exit; one global position','costs_pct':[0.12,0.25,0.35]})
        conn=psycopg2.connect(os.environ['SIGNALS2_DATABASE_URL'],connect_timeout=10)
        conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '90s'")
            cur.execute("SET LOCAL lock_timeout = '3s'")
            cur.execute('''WITH raw AS (SELECT o.opportunity_id,o.created_at,o.symbol,
                CASE WHEN o.created_at < '2026-11-18 00:00+00' THEN 'development'
                     WHEN o.created_at < '2026-11-25 00:00+00' THEN 'validation' WHEN o.created_at < '2026-12-01 00:00+00' THEN 'recent' ELSE 'forward' END period,
                o.technical_features->>'5m_trend' trend,
                CASE WHEN jsonb_typeof(o.technical_features->'5m_rsi')='number' THEN (o.technical_features->>'5m_rsi')::double precision END rsi,
                CASE WHEN jsonb_typeof(o.technical_features->'5m_macd_hist')='number' THEN (o.technical_features->>'5m_macd_hist')::double precision END macd,
                CASE WHEN jsonb_typeof(o.technical_features->'5m_momentum_3')='number' THEN (o.technical_features->>'5m_momentum_3')::double precision END mom,
                CASE WHEN jsonb_typeof(o.technical_features->'5m_volume_ratio')='number' THEN (o.technical_features->>'5m_volume_ratio')::double precision END vol,
                CASE WHEN jsonb_typeof(o.technical_features->'5m_atr_pct')='number' THEN (o.technical_features->>'5m_atr_pct')::double precision END atr,
                x.return_1m_pct,x.return_5m_pct,x.return_10m_pct,x.return_30m_pct,x.return_1h_pct
                FROM signals2_opportunities o JOIN signals2_outcomes x USING(opportunity_id)
                WHERE x.outcome_complete AND o.direction='SHORT'
                AND o.strategy_version='SIGNALS2_SCANNER_MEMORY_AI_V1'
                AND o.symbol IN ('BTCUSDT','ETHUSDT','SOLUSDT','XRPUSDT','BNBUSDT','DOGEUSDT','ADAUSDT','AVAXUSDT','LINKUSDT','LTCUSDT','BCHUSDT','DOTUSDT','TRXUSDT','ZECUSDT','SUIUSDT','TONUSDT','NEARUSDT','APTUSDT','UNIUSDT','AAVEUSDT')
                AND extract(hour FROM o.created_at AT TIME ZONE 'UTC')>=8 AND extract(hour FROM o.created_at AT TIME ZONE 'UTC')<16
                AND (o.created_at < '2026-12-01 00:00+00' OR o.created_at >= '2026-12-02 03:15+00') AND o.created_at <= now()-interval '24 hours 5 minutes' AND NOT (o.created_at >= '2026-11-17 23:00+00' AND o.created_at < '2026-11-18 00:00+00') AND NOT (o.created_at >= '2026-11-24 23:00+00' AND o.created_at < '2026-11-25 00:00+00'))
                SELECT period,CASE WHEN trend='BULLISH' THEN 'rsi_reverse' ELSE 'combined' END rule,
                created_at,symbol,rsi,atr,vol,return_1m_pct,return_5m_pct,return_10m_pct,return_30m_pct,return_1h_pct
                FROM raw WHERE atr>=0 AND vol>=0 AND rsi BETWEEN 0 AND 100 AND
                (trend='BULLISH' AND rsi>70)
                ORDER BY created_at,symbol,opportunity_id''')
            rows=cur.fetchall()
        conn.close(); conn=None
        groups=defaultdict(list); invalid=0
        for period,rule,ts,symbol,rsi,atr,vol,*returns in rows:
            if any(v is None or not math.isfinite(float(v)) or abs(float(v))>=100 for v in returns) or any(v is None or not math.isfinite(float(v)) for v in (rsi,atr,vol)):
                invalid+=1; continue
            groups[period].append((ts,symbol,float(rsi),float(atr),float(vol),[float(v) for v in returns]))
        emit('COVERAGE',{'matched':len(rows),'invalid':invalid,'periods':{p:len(groups[p]) for p in ('development','validation','recent','forward')}})
        for period in ('development','validation','recent','forward'):
            candidates=groups[period]
            for cost in (0.12,0.25,0.35):
                trades=replay(candidates,cost)
                emit('FROZEN',dict(period=period,cost=cost,**stats(trades)))
                if cost==0.25:
                    by_symbol=defaultdict(list)
                    for t in trades: by_symbol[t[1]].append(t)
                    emit('SYMBOLS',{'period':period,'results':[dict(symbol=k,**stats(v)) for k,v in sorted(by_symbol.items())]})
            # Stage 13 candidate frozen independently of the original baseline.
            high_atr = [r for r in candidates if r[3] >= 0.4 and (period != 'forward' or r[0] >= datetime(2026, 12, 2, 4, 0, tzinfo=timezone.utc))]
            for cost in (0.12, 0.25, 0.35):
                emit('HIGH_ATR_FROZEN', dict(period=period, cost=cost,
                     checkpoint_stop=1.0, **stats(replay(high_atr, cost, 1.0))))
            # Exploratory variations on development only; never select from forward data.
            if period=='development':
                for name,subset in [('all',candidates),('rsi75',[r for r in candidates if r[2]>=75]),('rsi80',[r for r in candidates if r[2]>=80]),('atr_low',[r for r in candidates if r[3]<0.15]),('atr_medium',[r for r in candidates if 0.15<=r[3]<0.4]),('atr_high',[r for r in candidates if r[3]>=0.4])]:
                    for stop in (None,0.5,1.0):
                        emit('EXPLORATORY',dict(filter=name,checkpoint_stop=stop,cost=0.25,**stats(replay(subset,0.25,stop))))
        emit('COMPLETE','read-only; forward cutoff fixed; checkpoint proxies only; no actual fills or intrabar stops; costs assumed; no orders or sends; forward sample may be empty')
    except Exception as exc:
        emit('FAIL',{'type':type(exc).__name__,'sqlstate':getattr(exc,'pgcode',None)})
    finally:
        if conn is not None: conn.close()


def run_profitability_intelligence_dec2026():
    """Read-only cohort research; no live confidence or order decisions."""
    import json
    import psycopg2
    conn = None
    def emit(label, data):
        print('PROFITABILITY INTELLIGENCE: '+label+' '+json.dumps(data, default=str, separators=(',', ':')), flush=True)
    try:
        emit('START', {'cost_pct':0.25,'stress_pct':0.35,'forward_cutoff':'2026-12-02 04:00 UTC','mode':'historical cohort research only'})
        conn=psycopg2.connect(os.environ['SIGNALS2_DATABASE_URL'],connect_timeout=10)
        conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '90s'")
            cur.execute("SET LOCAL lock_timeout = '3s'")
            cur.execute('''WITH raw AS MATERIALIZED (
                SELECT o.created_at,o.symbol,o.direction,
                CASE WHEN o.created_at < '2026-11-18 00:00+00' THEN 'development'
                     WHEN o.created_at < '2026-11-25 00:00+00' THEN 'validation'
                     WHEN o.created_at < '2026-12-01 00:00+00' THEN 'recent' ELSE 'forward' END AS period,
                o.technical_features->>'5m_trend' trend,
                CASE WHEN jsonb_typeof(o.technical_features->'5m_rsi')='number' THEN (o.technical_features->>'5m_rsi')::double precision END rsi,
                CASE WHEN jsonb_typeof(o.technical_features->'5m_atr_pct')='number' THEN (o.technical_features->>'5m_atr_pct')::double precision END atr,
                x.return_1m_pct::double precision r1,x.return_10m_pct::double precision r10,
                x.return_30m_pct::double precision r30,x.return_1h_pct::double precision r60
                FROM signals2_opportunities o JOIN signals2_outcomes x USING(opportunity_id)
                WHERE x.outcome_complete AND o.direction IN ('LONG','SHORT')
                AND o.strategy_version='SIGNALS2_SCANNER_MEMORY_AI_V1'
                AND o.symbol IN ('BTCUSDT','ETHUSDT','SOLUSDT','XRPUSDT','BNBUSDT','DOGEUSDT','ADAUSDT','AVAXUSDT','LINKUSDT','LTCUSDT','BCHUSDT','DOTUSDT','TRXUSDT','ZECUSDT','SUIUSDT','TONUSDT','NEARUSDT','APTUSDT','UNIUSDT','AAVEUSDT')
                AND o.created_at <= now()-interval '24 hours 5 minutes'
                AND (o.created_at < '2026-12-01 00:00+00' OR o.created_at >= '2026-12-02 04:00+00')
                AND NOT (o.created_at >= '2026-11-17 22:55+00' AND o.created_at < '2026-11-18 00:00+00')
                AND NOT (o.created_at >= '2026-11-24 22:55+00' AND o.created_at < '2026-11-25 00:00+00')
                AND NOT (o.created_at >= '2026-11-30 22:55+00' AND o.created_at < '2026-12-01 00:00+00')),
                scored AS (SELECT period,direction,symbol,trend,(created_at AT TIME ZONE 'UTC')::date AS obs_day,
                CASE WHEN atr<0.15 THEN 'low' WHEN atr<0.4 THEN 'medium' ELSE 'high' END AS volatility,
                CASE WHEN rsi<30 THEN 'oversold' WHEN rsi>70 THEN 'overbought' ELSE 'middle' END AS rsi_band,
                horizon,(ret-r1)/nullif(1+(CASE WHEN direction='LONG' THEN 1 ELSE -1 END)*r1/100,0)-0.25 net
                FROM raw CROSS JOIN LATERAL (VALUES (10,r10),(30,r30),(60,r60)) h(horizon,ret)
                WHERE atr>=0 AND atr<100 AND rsi BETWEEN 0 AND 100 AND abs(r1)<100 AND abs(ret)<100
                AND trend IN ('STRONG_BEARISH','BEARISH','NEUTRAL','BULLISH','STRONG_BULLISH')),
                daily AS (SELECT period,direction,trend,volatility,rsi_band,horizon,obs_day,
                count(*) n, sum(net) total, sum(greatest(net,0)) wins, sum(greatest(-net,0)) losses,
                sum((net>0)::int) positives, avg(net) daily_mean
                FROM scored GROUP BY period,direction,trend,volatility,rsi_band,horizon,obs_day),
                agg AS MATERIALIZED (SELECT period,direction,trend,volatility,rsi_band,horizon,
                sum(n) n,count(*) days,sum(total)/sum(n) net25,avg(daily_mean) day_mean,
                sum(wins)/nullif(sum(losses),0) pf25,100.0*sum(positives)/sum(n) win_pct,
                avg(daily_mean)-0.25/sqrt(count(*)::double precision) ranking_score
                FROM daily GROUP BY period,direction,trend,volatility,rsi_band,horizon),
                ranked AS (SELECT *,row_number() OVER(PARTITION BY direction ORDER BY ranking_score DESC,trend,volatility,rsi_band,horizon) AS cohort_rank
                FROM agg WHERE period='development' AND n>=200 AND days>=20),
                chosen AS (SELECT direction,trend,volatility,rsi_band,horizon,cohort_rank FROM ranked WHERE cohort_rank<=5)
                SELECT a.period,a.direction,a.trend,a.volatility,a.rsi_band,a.horizon,a.n,a.days,
                round(a.net25::numeric,5) net25,round((a.net25-0.10)::numeric,5) net35,
                round(a.day_mean::numeric,5) equal_day_net25,round(a.pf25::numeric,4) pf25,
                round(a.win_pct::numeric,2) win_pct,c.cohort_rank
                FROM agg a JOIN chosen c USING(direction,trend,volatility,rsi_band,horizon)
                ORDER BY a.direction,c.cohort_rank,a.period''')
            names=[d[0] for d in cur.description]
            rows=[dict(zip(names,row)) for row in cur.fetchall()]
        for row in rows:
            emit('COHORT',row)
        emit('COMPLETE',{'rows':len(rows),'live_decisions_changed':False,'limitations':'overlapping observations; delayed checkpoint entry; fixed time exits; no actual fills, liquidity history or stop ordering; ranking heuristic not calibrated confidence; historical periods reused; forward rows descriptive only'})
    except Exception as exc:
        emit('FAIL',{'type':type(exc).__name__,'sqlstate':getattr(exc,'pgcode',None),'statement_position':getattr(getattr(exc,'diag',None),'statement_position',None)})
    finally:
        if conn is not None: conn.close()



def run_memory_optimisation_stage15():
    """Chronological shadow memory experiment, never changes production scores."""
    import json, math, psycopg2
    from collections import defaultdict, deque
    from datetime import timedelta, timezone
    conn = None
    def emit(label, data):
        print('MEMORY OPTIMISATION: '+label+' '+json.dumps(data,default=str,separators=(',',':')),flush=True)
    try:
        emit('START',dict(mode='walk-forward shadow',cost_pct=0.25,stress_pct=0.35,
             lookback_days=28,min_samples=30,min_days=10,minimum_stress_mean_pct=0.05,
             minimum_stress_pf=1.2,entry='1m checkpoint',exit='60m checkpoint',
             maturity_minutes=1445,forward_cutoff='2026-12-02 04:00 UTC'))
        conn=psycopg2.connect(os.environ['SIGNALS2_DATABASE_URL'],connect_timeout=10)
        conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '90s'")
            cur.execute("SET LOCAL lock_timeout = '3s'")
            cur.execute("WITH raw AS MATERIALIZED (\n                SELECT o.created_at,o.symbol,o.direction,\n                CASE WHEN o.created_at < '2026-11-18 00:00+00' THEN 'development'\n                     WHEN o.created_at < '2026-11-25 00:00+00' THEN 'validation'\n                     WHEN o.created_at < '2026-12-01 00:00+00' THEN 'recent' ELSE 'forward' END AS period,\n                o.technical_features->>'5m_trend' trend,\n                CASE WHEN jsonb_typeof(o.technical_features->'5m_rsi')='number' THEN (o.technical_features->>'5m_rsi')::double precision END rsi,\n                CASE WHEN jsonb_typeof(o.technical_features->'5m_atr_pct')='number' THEN (o.technical_features->>'5m_atr_pct')::double precision END atr,\n                x.return_1m_pct::double precision r1,x.return_10m_pct::double precision r10,\n                x.return_30m_pct::double precision r30,x.return_1h_pct::double precision r60\n                FROM signals2_opportunities o JOIN signals2_outcomes x USING(opportunity_id)\n                WHERE x.outcome_complete AND o.direction IN ('LONG','SHORT')\n                AND o.strategy_version='SIGNALS2_SCANNER_MEMORY_AI_V1'\n                AND o.symbol IN ('BTCUSDT','ETHUSDT','SOLUSDT','XRPUSDT','BNBUSDT','DOGEUSDT','ADAUSDT','AVAXUSDT','LINKUSDT','LTCUSDT','BCHUSDT','DOTUSDT','TRXUSDT','ZECUSDT','SUIUSDT','TONUSDT','NEARUSDT','APTUSDT','UNIUSDT','AAVEUSDT')\n                AND o.created_at <= now()-interval '24 hours 5 minutes'\n                AND (o.created_at < '2026-12-01 00:00+00' OR o.created_at >= '2026-12-02 04:00+00')\n                AND NOT (o.created_at >= '2026-11-17 22:55+00' AND o.created_at < '2026-11-18 00:00+00')\n                AND NOT (o.created_at >= '2026-11-24 22:55+00' AND o.created_at < '2026-11-25 00:00+00')\n                AND NOT (o.created_at >= '2026-11-30 22:55+00' AND o.created_at < '2026-12-01 00:00+00')) SELECT period,created_at,symbol,direction,trend,rsi,atr,r1,r60\n FROM raw WHERE atr>=0 AND atr<100 AND rsi BETWEEN 0 AND 100 AND abs(r1)<100 AND abs(r60)<100\n AND trend IN ('STRONG_BEARISH','BEARISH','NEUTRAL','BULLISH','STRONG_BULLISH')\n ORDER BY created_at,symbol,direction")
            rows=cur.fetchall()
        conn.close(); conn=None
        history=defaultdict(deque); pending=deque(); cohort_free={}
        trades=defaultdict(list); free={}; coverage=defaultdict(int); invalid=0
        day=None; scores={}
        for period,ts,symbol,direction,trend,rsi,atr,r1,r60 in rows:
            vals=[float(v) for v in (rsi,atr,r1,r60)]
            if not all(math.isfinite(v) for v in vals):
                invalid+=1; continue
            rsi,atr,r1,r60=vals
            ts=ts.astimezone(timezone.utc)
            key=(direction,trend,'low' if atr<0.15 else 'medium' if atr<0.4 else 'high',
                 'oversold' if rsi<30 else 'overbought' if rsi>70 else 'middle')
            gross=(r60-r1)/(1+(1 if direction=='LONG' else -1)*r1/100)
            if ts.date()!=day:
                day=ts.date(); boundary=ts.replace(hour=0,minute=0,second=0,microsecond=0)
                while pending and pending[0][0]+timedelta(minutes=1445)<=boundary:
                    t,k,g=pending.popleft(); history[k].append((t,g))
                scores={}
                for k,h in history.items():
                    while h and h[0][0]<boundary-timedelta(days=28): h.popleft()
                    if len(h)<30 or len({t.date() for t,g in h})<10: continue
                    stress=[g-0.35 for t,g in h]
                    mean=sum(stress)/len(stress); loss=sum(-v for v in stress if v<0)
                    pf=sum(v for v in stress if v>0)/loss if loss else None
                    if mean>=0.05 and pf is not None and pf>=1.2: scores[k]=mean
            coverage[period]+=1
            # One non-overlapping observation per cohort, across symbols, for training.
            if key not in cohort_free or ts>=cohort_free[key]:
                pending.append((ts,key,gross)); cohort_free[key]=ts+timedelta(minutes=61)
            # Same deterministic ordering and global position constraint for both policies.
            for policy in ('baseline','memory_gate'):
                if policy=='memory_gate' and key not in scores: continue
                k=(period,policy)
                if k in free and ts<free[k]: continue
                trades[k].append((ts,gross)); free[k]=ts+timedelta(minutes=61)
        emit('COVERAGE',dict(rows=len(rows),invalid=invalid,periods=dict(coverage)))
        for period in ('development','validation','recent','forward'):
            for policy in ('baseline','memory_gate'):
                t=trades[(period,policy)]
                for cost in (0.25,0.35):
                    v=[g-cost for _,g in t]; w=[x for x in v if x>0]; l=[x for x in v if x<0]
                    equity=peak=dd=0.0
                    for x in v:
                        equity+=x; peak=max(peak,equity); dd=max(dd,peak-equity)
                    emit('RESULT',dict(period=period,policy=policy,cost_pct=cost,n=len(v),
                         net_usdt_500=round(5*sum(v),4),mean_net_pct=round(sum(v)/len(v),6) if v else None,
                         pf=round(sum(w)/-sum(l),4) if l else None,
                         win_pct=round(100*len(w)/len(v),2) if v else None,
                         mean_win_usdt=round(5*sum(w)/len(w),4) if w else None,
                         drawdown_usdt_500=round(5*dd,4),active_days=len({ts.date() for ts,g in t})))
        emit('COMPLETE',dict(live_decisions_changed=False,limitations='historical complete-case selection; checkpoint proxies; no actual fills or stops; training availability approximated by 24h5m lag, not verified historical completion timestamp; cohorts can overlap each other; experimental thresholds; not calibrated confidence; historical periods reused'))
    except Exception as exc:
        emit('FAIL',dict(type=type(exc).__name__,sqlstate=getattr(exc,'pgcode',None),statement_position=getattr(getattr(exc,'diag',None),'statement_position',None)))
    finally:
        if conn is not None: conn.close()

def run_ai_analyst_stage16():
    """Deterministic evidence analyst; no additional AI API calls or production changes."""
    import json, math, psycopg2
    from collections import defaultdict, deque
    from datetime import timedelta, timezone
    conn = None
    def emit(label, data):
        print('AI ANALYST SHADOW: '+label+' '+json.dumps(data,default=str,separators=(',',':')),flush=True)
    try:
        emit('START',dict(mode='technical evidence walk-forward shadow', ai_enabled=os.environ.get('SIGNALS2_AI_ENABLED','').strip().lower()=='true', api_key_configured=bool(os.environ.get('OPENAI_API_KEY','').strip()), analyst_loaded=ai_analyst is not None,cost_pct=0.25,stress_pct=0.35,
             lookback_days=28,min_samples=30,min_days=10,minimum_stress_mean_pct=0.05,
             minimum_stress_pf=1.2,entry='1m checkpoint',exit='60m checkpoint',
             maturity_minutes=1445,forward_cutoff='2026-12-02 04:00 UTC'))
        conn=psycopg2.connect(os.environ['SIGNALS2_DATABASE_URL'],connect_timeout=10)
        conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '90s'")
            cur.execute("SET LOCAL lock_timeout = '3s'")
            cur.execute("WITH raw AS MATERIALIZED (\n                SELECT o.created_at,o.symbol,o.direction,\n                CASE WHEN o.created_at < '2026-11-18 00:00+00' THEN 'development'\n                     WHEN o.created_at < '2026-11-25 00:00+00' THEN 'validation'\n                     WHEN o.created_at < '2026-12-01 00:00+00' THEN 'recent' ELSE 'forward' END AS period,\n                o.technical_features->>'5m_trend' trend,\n                CASE WHEN jsonb_typeof(o.technical_features->'5m_momentum_3')='number' THEN (o.technical_features->>'5m_momentum_3')::double precision END mom,\n                CASE WHEN jsonb_typeof(o.technical_features->'5m_macd_hist')='number' THEN (o.technical_features->>'5m_macd_hist')::double precision END macd,\n                CASE WHEN jsonb_typeof(o.technical_features->'5m_volume_ratio')='number' THEN (o.technical_features->>'5m_volume_ratio')::double precision END vol,\n                CASE WHEN jsonb_typeof(o.ai_analysis->'ai_score')='number' AND o.ai_analysis->>'available'='true' THEN (o.ai_analysis->>'ai_score')::double precision END ai_score,\n                CASE WHEN jsonb_typeof(o.technical_features->'5m_rsi')='number' THEN (o.technical_features->>'5m_rsi')::double precision END rsi,\n                CASE WHEN jsonb_typeof(o.technical_features->'5m_atr_pct')='number' THEN (o.technical_features->>'5m_atr_pct')::double precision END atr,\n                x.return_1m_pct::double precision r1,x.return_10m_pct::double precision r10,\n                x.return_30m_pct::double precision r30,x.return_1h_pct::double precision r60\n                FROM signals2_opportunities o JOIN signals2_outcomes x USING(opportunity_id)\n                WHERE x.outcome_complete AND o.direction IN ('LONG','SHORT')\n                AND o.strategy_version='SIGNALS2_SCANNER_MEMORY_AI_V1'\n                AND o.symbol IN ('BTCUSDT','ETHUSDT','SOLUSDT','XRPUSDT','BNBUSDT','DOGEUSDT','ADAUSDT','AVAXUSDT','LINKUSDT','LTCUSDT','BCHUSDT','DOTUSDT','TRXUSDT','ZECUSDT','SUIUSDT','TONUSDT','NEARUSDT','APTUSDT','UNIUSDT','AAVEUSDT')\n                AND o.created_at <= now()-interval '24 hours 5 minutes'\n                AND (o.created_at < '2026-12-01 00:00+00' OR o.created_at >= '2026-12-02 04:00+00')\n                AND NOT (o.created_at >= '2026-11-17 22:55+00' AND o.created_at < '2026-11-18 00:00+00')\n                AND NOT (o.created_at >= '2026-11-24 22:55+00' AND o.created_at < '2026-11-25 00:00+00')\n                AND NOT (o.created_at >= '2026-11-30 22:55+00' AND o.created_at < '2026-12-01 00:00+00')) SELECT period,created_at,symbol,direction,trend,rsi,atr,r1,r60,mom,macd,vol,ai_score\n FROM raw WHERE atr>=0 AND atr<100 AND rsi BETWEEN 0 AND 100 AND abs(r1)<100 AND abs(r60)<100\n AND mom IS NOT NULL AND macd IS NOT NULL AND vol>=0 AND trend IN ('STRONG_BEARISH','BEARISH','NEUTRAL','BULLISH','STRONG_BULLISH')\n ORDER BY created_at,symbol,direction")
            rows=cur.fetchall()
        conn.close(); conn=None
        history=defaultdict(deque); pending=deque(); cohort_free={}
        trades=defaultdict(list); free={}; coverage=defaultdict(int); invalid=0
        day=None; scores={}; ai_bands=defaultdict(list); evidence_counts=defaultdict(int)
        for period,ts,symbol,direction,trend,rsi,atr,r1,r60,mom,macd,vol,ai_score in rows:
            vals=[float(v) for v in (rsi,atr,r1,r60,mom,macd,vol)]
            if not all(math.isfinite(v) for v in vals):
                invalid+=1; continue
            rsi,atr,r1,r60,mom,macd,vol=vals
            ts=ts.astimezone(timezone.utc)
            sign=1 if direction=='LONG' else -1
            setup=('momentum' if sign*mom>0 and sign*macd>0 and vol>=1.2 else
                   'reversal' if (direction=='LONG' and rsi<30 or direction=='SHORT' and rsi>70) else 'other')
            key=(direction,trend,setup,ts.hour//8,'low' if atr<0.15 else 'medium' if atr<0.4 else 'high',
                 'oversold' if rsi<30 else 'overbought' if rsi>70 else 'middle')
            gross=(r60-r1)/(1+(1 if direction=='LONG' else -1)*r1/100)
            if ts.date()!=day:
                day=ts.date(); boundary=ts.replace(hour=0,minute=0,second=0,microsecond=0)
                while pending and pending[0][0]+timedelta(minutes=1445)<=boundary:
                    t,k,g=pending.popleft(); history[k].append((t,g))
                scores={}
                for k,h in history.items():
                    while h and h[0][0]<boundary-timedelta(days=28): h.popleft()
                    if len(h)<30 or len({t.date() for t,g in h})<10: continue
                    stress=[g-0.35 for t,g in h]
                    mean=sum(stress)/len(stress); loss=sum(-v for v in stress if v<0)
                    pf=sum(v for v in stress if v>0)/loss if loss else None
                    if mean>=0.05 and pf is not None and pf>=1.2: scores[k]=mean
            coverage[period]+=1
            evidence_counts[(period,direction,setup)]+=1
            band='unavailable_or_invalid'
            if ai_score is not None and math.isfinite(float(ai_score)) and 0<=float(ai_score)<=100:
                band=str(min(9,int(float(ai_score)//10))*10)+'-'+str(min(9,int(float(ai_score)//10))*10+10)
            ai_bands[(period,direction,band)].append(gross-0.25)
            # One non-overlapping observation per cohort, across symbols, for training.
            if key not in cohort_free or ts>=cohort_free[key]:
                pending.append((ts,key,gross)); cohort_free[key]=ts+timedelta(minutes=61)
            # Same deterministic ordering and global position constraint for both policies.
            for policy in ('baseline','evidence_gate'):
                if policy=='evidence_gate' and (key not in scores or setup=='other'): continue
                k=(period,policy)
                if k in free and ts<free[k]: continue
                trades[k].append((ts,gross)); free[k]=ts+timedelta(minutes=61)
        emit('COVERAGE',dict(rows=len(rows),invalid=invalid,periods=dict(coverage)))
        for period in ('development','validation','recent','forward'):
            for policy in ('baseline','evidence_gate'):
                t=trades[(period,policy)]
                for cost in (0.25,0.35):
                    v=[g-cost for _,g in t]; w=[x for x in v if x>0]; l=[x for x in v if x<0]
                    equity=peak=dd=0.0
                    for x in v:
                        equity+=x; peak=max(peak,equity); dd=max(dd,peak-equity)
                    emit('RESULT',dict(period=period,policy=policy,cost_pct=cost,n=len(v),
                         net_usdt_500=round(5*sum(v),4),mean_net_pct=round(sum(v)/len(v),6) if v else None,
                         pf=round(sum(w)/-sum(l),4) if l else None,
                         win_pct=round(100*len(w)/len(v),2) if v else None,
                         mean_win_usdt=round(5*sum(w)/len(w),4) if w else None,
                         drawdown_usdt_500=round(5*dd,4),active_days=len({ts.date() for ts,g in t})))
        for (period,direction,band),v in sorted(ai_bands.items()):
            emit('AI SCORE AUDIT',dict(period=period,direction=direction,band=band,n=len(v),mean_net_pct=round(sum(v)/len(v),6),net_positive_pct=round(100*sum(x>0 for x in v)/len(v),2)))
        for (period,direction,setup),n in sorted(evidence_counts.items()):
            emit('SETUP COVERAGE',dict(period=period,direction=direction,setup=setup,n=n))
        emit('COMPLETE',dict(live_decisions_changed=False,limitations='AI score audit observational and overlapping, not causal or calibrated; no new AI calls or API connectivity test; deterministic setup classification; historical complete-case selection; checkpoint proxies; no actual fills or stops; training availability approximated by 24h5m lag, not verified historical completion timestamp; cohorts can overlap each other; experimental thresholds; not calibrated confidence; historical periods reused'))
    except Exception as exc:
        emit('FAIL',dict(type=type(exc).__name__,sqlstate=getattr(exc,'pgcode',None),statement_position=getattr(getattr(exc,'diag',None),'statement_position',None)))
    finally:
        if conn is not None: conn.close()

def run_stage161_api_probe():
    """One tiny synthetic request per process; no secrets or response text logged."""
    def emit(**data):
        print('STAGE 16.1 API: '+json.dumps(data), flush=True)
    key=os.environ.get('OPENAI_API_KEY','').strip()
    if not key or os.environ.get('SIGNALS2_AI_ENABLED','').strip().lower()!='true':
        emit(status='SKIP', reason='AI disabled or key missing'); return
    try:
        req=urllib.request.Request('https://api.openai.com/v1/chat/completions',
            data=json.dumps(dict(model='gpt-4o-mini',messages=[dict(role='user',content='Reply OK.')],max_tokens=8)).encode(),
            headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'},method='POST')
        with urllib.request.urlopen(req,timeout=20) as response:
            data=json.loads(response.read(32768))
        emit(status='PASS' if data.get('choices') else 'INVALID_RESPONSE',model='gpt-4o-mini')
    except urllib.error.HTTPError as exc:
        code='unknown'
        try:
            value=json.loads(exc.read(8192)).get('error',{}).get('code')
            if value in ('insufficient_quota','rate_limit_exceeded','invalid_api_key','model_not_found','billing_hard_limit_reached'): code=value
        except Exception: pass
        emit(status='HTTP_ERROR',http_status=exc.code,error_code=code)
    except Exception as exc:
        emit(status='FAIL',error_type=type(exc).__name__)


def stage161_short_replay(candles, stop_pct=1.0, target_pct=0.8):
    """Short at first open; conservative stop-first, gap-aware stop, capped target."""
    entry=float(candles[0]['open']); stop=entry*(1+stop_pct/100); target=entry*(1-target_pct/100)
    for c in candles:
        op,hi,lo=map(float,(c['open'],c['high'],c['low']))
        if hi>=stop:
            return 100*(entry-max(op,stop))/entry,'STOP'
        if lo<=target:
            return 100*(entry-target)/entry,'TARGET'
    return 100*(entry-float(candles[-1]['close']))/entry,'TIME'


def run_stage161_forward_replay():
    """Bounded forward-only diagnostic, no database writes or signal changes."""
    import psycopg2
    from datetime import timedelta
    def emit(label, **data):
        print('STAGE 16.1 REPLAY: '+label+' '+json.dumps(data,default=str),flush=True)
    conn=None
    try:
        emit('START',cutoff='2026-12-02 08:15 UTC',window='rolling 24h',max_candidates=12,stop_pct=1.0,target_pct=0.8,costs=[0.25,0.35])
        conn=psycopg2.connect(os.environ['SIGNALS2_DATABASE_URL'],connect_timeout=10)
        conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '30s'")
            cur.execute("SET LOCAL lock_timeout = '3s'")
            cur.execute('''SELECT created_at,symbol FROM signals2_opportunities
                WHERE strategy_version='SIGNALS2_SCANNER_MEMORY_AI_V1' AND direction='SHORT'
                AND symbol IN ('BTCUSDT','ETHUSDT','SOLUSDT','XRPUSDT','BNBUSDT','DOGEUSDT','ADAUSDT','AVAXUSDT','LINKUSDT','LTCUSDT','BCHUSDT','DOTUSDT','TRXUSDT','ZECUSDT','SUIUSDT','TONUSDT','NEARUSDT','APTUSDT','UNIUSDT','AAVEUSDT')
                AND created_at >= greatest('2026-12-02 08:15+00'::timestamptz,now()-interval '24 hours')
                AND created_at <= now()-interval '65 minutes'
                AND extract(hour FROM created_at AT TIME ZONE 'UTC')>=8 AND extract(hour FROM created_at AT TIME ZONE 'UTC')<16
                AND technical_features->>'5m_trend'='BULLISH'
                AND CASE WHEN jsonb_typeof(technical_features->'5m_rsi')='number' THEN (technical_features->>'5m_rsi')::double precision BETWEEN 70 AND 100 AND (technical_features->>'5m_rsi')::double precision>70 ELSE false END
                ORDER BY created_at,symbol,opportunity_id LIMIT 500''')
            rows=cur.fetchall()
        conn.close(); conn=None
        results=[]; missing=0; attempted=0; free_at=None
        for ts,symbol in rows:
            if free_at is not None and ts<free_at: continue
            if attempted>=12: break
            start=(int(ts.timestamp())//60+2)*60000
            end=start+59*60000
            free_at=datetime.fromtimestamp(end/1000,timezone.utc)
            attempted+=1
            try:
                candles=bitget_market.get_historical_1m_candles(symbol,start,end)
                if len(candles)!=59 or [c['timestamp'] for c in candles]!=list(range(start,end,60000)): raise ValueError('coverage')
                gross,reason=stage161_short_replay(candles)
                results.append(gross)
                emit('TRADE',symbol=symbol,observed_at=ts,entry_ms=start,exit_reason=reason,gross_pct=round(gross,6))
            except Exception as exc:
                missing+=1; emit('MISSING',symbol=symbol,observed_at=ts,error_type=type(exc).__name__)
            time.sleep(1)
        for cost in (0.25,0.35):
            vals=[5*(v-cost) for v in results]; wins=[v for v in vals if v>0]; losses=[v for v in vals if v<0]
            emit('RESULT',cost_pct=cost,n=len(vals),net_usdt_500=round(sum(vals),4),wins=len(wins),losses=len(losses),mean_win_usdt=round(sum(wins)/len(wins),4) if wins else None,mean_loss_usdt=round(sum(losses)/len(losses),4) if losses else None)
        emit('COMPLETE',candidate_rows=len(rows),attempted=attempted,missing=missing,live_decisions_changed=False,limitations='rolling repeated sample, not cumulative; bounded oldest-first; no real fills; OHLC stop-first; assumed costs; experimental exit rules; no confidence calibration')
    except Exception as exc:
        emit('FAIL',error_type=type(exc).__name__,sqlstate=getattr(exc,'pgcode',None))
    finally:
        if conn is not None: conn.close()


def run_stage17_paper():
    """Persistent forward OHLC paper ledger, isolated from signal decisions."""
    import psycopg2
    def emit(label, **data):
        print('STAGE 17 PAPER: '+label+' '+json.dumps(data,default=str),flush=True)
    conn=None
    try:
        if not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED:
            emit('SKIP',reason='development safety guard'); return
        conn=psycopg2.connect(os.environ['SIGNALS2_DATABASE_URL'],connect_timeout=10)
        with conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout='3s'")
            cur.execute("SET LOCAL statement_timeout='30s'")
            cur.execute('SELECT pg_try_advisory_xact_lock(17020261203)')
            if not cur.fetchone()[0]: return
            cur.execute('''CREATE TABLE IF NOT EXISTS signals2_paper_stage17 (
                observed_at timestamptz NOT NULL, symbol text NOT NULL,
                direction text NOT NULL, entry_ms bigint NOT NULL, reserved_until_ms bigint NOT NULL,
                entry_price double precision NOT NULL, stop_price double precision NOT NULL,
                target_price double precision NOT NULL, gross_pct double precision NOT NULL,
                exit_reason text NOT NULL, recorded_at timestamptz DEFAULT now(),
                PRIMARY KEY(observed_at,symbol,direction))''')
            cur.execute('SELECT max(reserved_until_ms) FROM signals2_paper_stage17')
            free=cur.fetchone()[0] or 0
            cur.execute('''SELECT DISTINCT created_at,symbol,direction FROM signals2_opportunities
                WHERE strategy_version='SIGNALS2_SCANNER_MEMORY_AI_V1'
                AND symbol IN ('BTCUSDT','ETHUSDT','SOLUSDT','XRPUSDT','BNBUSDT','DOGEUSDT','ADAUSDT','AVAXUSDT','LINKUSDT','LTCUSDT','BCHUSDT','DOTUSDT','TRXUSDT','ZECUSDT','SUIUSDT','TONUSDT','NEARUSDT','APTUSDT','UNIUSDT','AAVEUSDT')
                AND created_at >= '2026-12-02 21:15+00'::timestamptz
                AND created_at >= to_timestamp(%s / 1000.0)
                AND created_at <= now()-interval '65 minutes'
                AND extract(hour FROM created_at AT TIME ZONE 'UTC')>=8 AND extract(hour FROM created_at AT TIME ZONE 'UTC')<16
                AND CASE WHEN jsonb_typeof(technical_features->'5m_rsi')='number' THEN
                    (direction='SHORT' AND technical_features->>'5m_trend'='BULLISH' AND (technical_features->>'5m_rsi')::double precision>70 AND (technical_features->>'5m_rsi')::double precision<=100)
                    OR (direction='LONG' AND technical_features->>'5m_trend'='BEARISH' AND (technical_features->>'5m_rsi')::double precision>=0 AND (technical_features->>'5m_rsi')::double precision<30)
                    ELSE false END ORDER BY created_at,symbol,direction LIMIT 500''',(free,))
            rows=cur.fetchall(); added=0
            for ts,symbol,direction in rows:
                if ts.timestamp()*1000<free: continue
                if added>=12: break
                start=(int(ts.timestamp())//60+2)*60000; end=start+59*60000
                try:
                    candles=bitget_market.get_historical_1m_candles(symbol,start,end)
                    if [c['timestamp'] for c in candles]!=list(range(start,end,60000)): raise ValueError('coverage')
                    entry=float(candles[0]['open']); sign=1 if direction=='LONG' else -1
                    stop=entry*(1-sign*.01); target=entry*(1+sign*.008)
                    import math
                    for c in candles:
                        op,hi,lo,cl=map(float,(c['open'],c['high'],c['low'],c['close']))
                        if not all(math.isfinite(v) and v>0 for v in (op,hi,lo,cl)) or not lo<=min(op,cl)<=max(op,cl)<=hi: raise ValueError('ohlc')
                    gross=100*sign*(float(candles[-1]['close'])-entry)/entry; reason='TIME'
                    for c in candles:
                        op,hi,lo=map(float,(c['open'],c['high'],c['low']))
                        if (lo<=stop if sign==1 else hi>=stop):
                            gross=100*sign*((min(op,stop) if sign==1 else max(op,stop))-entry)/entry; reason='STOP'; break
                        if (hi>=target if sign==1 else lo<=target):
                            gross=.8; reason='TARGET'; break
                except Exception as exc:
                    emit('MISSING',symbol=symbol,observed_at=ts,error_type=type(exc).__name__); break
                cur.execute('''INSERT INTO signals2_paper_stage17(observed_at,symbol,direction,entry_ms,reserved_until_ms,entry_price,stop_price,target_price,gross_pct,exit_reason) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',(ts,symbol,direction,start,end,entry,stop,target,gross,reason))
                added+=cur.rowcount; free=end
                time.sleep(1)
            cur.execute('SELECT direction,gross_pct FROM signals2_paper_stage17 ORDER BY observed_at,symbol,direction')
            history=cur.fetchall()
        conn.commit()
        for side in ('ALL','LONG','SHORT'):
            for cost in (.25,.35):
                vals=[5*(g-cost) for d,g in history if side=='ALL' or d==side]; equity=1000.; peak=equity; dd=0.
                for v in vals:
                    equity+=v; peak=max(peak,equity); dd=max(dd,peak-equity)
                wins=[v for v in vals if v>0]
                emit('RESULT',direction=side,cost_pct=cost,n=len(vals),net_usdt=round(sum(vals),4),virtual_balance=round(equity,4),drawdown=round(dd,4),win_pct=round(100*len(wins)/len(vals),2) if vals else None,mean_win=round(sum(wins)/len(wins),4) if wins else None)
        emit('COMPLETE',added=added,total=len(history),live_decisions_changed=False,cutoff='2026-12-02 21:15 UTC',limitations='delayed OHLC simulation; fixed 500 notional; virtual 1000 starting balance; mirrored LONG exploratory; no actual fills; missing candle blocks progress; no capital sizing or confidence calibration')
    except Exception as exc:
        emit('FAIL',error_type=type(exc).__name__,sqlstate=getattr(exc,'pgcode',None))
    finally:
        if conn is not None: conn.close()


def run_stage171_paper():
    """Persistent forward OHLC paper ledger, isolated from signal decisions."""
    import psycopg2
    def emit(label, **data):
        print('STAGE 17.1 PAPER: '+label+' '+json.dumps(data,default=str),flush=True)
    conn=None
    try:
        if not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED:
            emit('SKIP',reason='development safety guard'); return
        conn=psycopg2.connect(os.environ['SIGNALS2_DATABASE_URL'],connect_timeout=10)
        with conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout='3s'")
            cur.execute("SET LOCAL statement_timeout='30s'")
            cur.execute('SELECT pg_try_advisory_xact_lock(17120261203)')
            if not cur.fetchone()[0]: return
            cur.execute('''CREATE TABLE IF NOT EXISTS signals2_paper_stage171 (
                observed_at timestamptz NOT NULL, symbol text NOT NULL,
                direction text NOT NULL, entry_ms bigint NOT NULL, reserved_until_ms bigint NOT NULL,
                entry_price double precision NOT NULL, stop_price double precision NOT NULL,
                target_price double precision NOT NULL, gross_pct double precision NOT NULL,
                exit_reason text NOT NULL, recorded_at timestamptz DEFAULT now(),
                PRIMARY KEY(observed_at,symbol,direction))''')
            cur.execute('SELECT max(reserved_until_ms) FROM signals2_paper_stage171')
            free=cur.fetchone()[0] or 0
            cur.execute('''SELECT DISTINCT created_at,symbol,direction FROM signals2_opportunities
                WHERE strategy_version='SIGNALS2_SCANNER_MEMORY_AI_V1'
                AND symbol IN ('BTCUSDT','ETHUSDT','SOLUSDT','XRPUSDT','BNBUSDT','DOGEUSDT','ADAUSDT','AVAXUSDT','LINKUSDT','LTCUSDT','BCHUSDT','DOTUSDT','TRXUSDT','ZECUSDT','SUIUSDT','TONUSDT','NEARUSDT','APTUSDT','UNIUSDT','AAVEUSDT')
                AND created_at >= '2026-12-02 21:15+00'::timestamptz
                AND created_at >= to_timestamp(%s / 1000.0)
                AND created_at <= now()-interval '65 minutes'
                AND CASE WHEN jsonb_typeof(technical_features->'5m_rsi')='number' THEN
                    (direction='SHORT' AND technical_features->>'5m_trend'='BULLISH' AND (technical_features->>'5m_rsi')::double precision>70 AND (technical_features->>'5m_rsi')::double precision<=100)
                    OR (direction='LONG' AND technical_features->>'5m_trend'='BEARISH' AND (technical_features->>'5m_rsi')::double precision>=0 AND (technical_features->>'5m_rsi')::double precision<30)
                    ELSE false END ORDER BY created_at,symbol,direction LIMIT 500''',(free,))
            rows=cur.fetchall(); added=0
            cur.execute("""SELECT CASE
                WHEN symbol NOT IN ('BTCUSDT','ETHUSDT','SOLUSDT','XRPUSDT','BNBUSDT','DOGEUSDT','ADAUSDT','AVAXUSDT','LINKUSDT','LTCUSDT','BCHUSDT','DOTUSDT','TRXUSDT','ZECUSDT','SUIUSDT','TONUSDT','NEARUSDT','APTUSDT','UNIUSDT','AAVEUSDT') THEN 'outside_allowlist'
                WHEN created_at > now()-interval '65 minutes' THEN 'awaiting_maturity'
                WHEN jsonb_typeof(technical_features->'5m_rsi') IS DISTINCT FROM 'number' THEN 'missing_rsi'
                WHEN (direction='SHORT' AND technical_features->>'5m_trend'='BULLISH' AND (technical_features->>'5m_rsi')::double precision>70 AND (technical_features->>'5m_rsi')::double precision<=100)
                  OR (direction='LONG' AND technical_features->>'5m_trend'='BEARISH' AND (technical_features->>'5m_rsi')::double precision>=0 AND (technical_features->>'5m_rsi')::double precision<30) THEN 'setup_match'
                ELSE 'setup_not_matched' END AS reason, count(*)
                FROM signals2_opportunities WHERE strategy_version='SIGNALS2_SCANNER_MEMORY_AI_V1'
                AND created_at >= greatest('2026-12-02 21:15+00'::timestamptz,now()-interval '24 hours') GROUP BY 1""")
            emit('COVERAGE',window='last 24h',counts=dict(cur.fetchall()),candidate_rows=len(rows),reserved_until_ms=free)
            overlap=0; missing=0
            for ts,symbol,direction in rows:
                if ts.timestamp()*1000<free:
                    overlap+=1; continue
                if added>=12: break
                start=(int(ts.timestamp())//60+2)*60000; end=start+59*60000
                try:
                    candles=bitget_market.get_historical_1m_candles(symbol,start,end)
                    if [c['timestamp'] for c in candles]!=list(range(start,end,60000)): raise ValueError('coverage')
                    entry=float(candles[0]['open']); sign=1 if direction=='LONG' else -1
                    stop=entry*(1-sign*.01); target=entry*(1+sign*.008)
                    import math
                    for c in candles:
                        op,hi,lo,cl=map(float,(c['open'],c['high'],c['low'],c['close']))
                        if not all(math.isfinite(v) and v>0 for v in (op,hi,lo,cl)) or not lo<=min(op,cl)<=max(op,cl)<=hi: raise ValueError('ohlc')
                    gross=100*sign*(float(candles[-1]['close'])-entry)/entry; reason='TIME'
                    for c in candles:
                        op,hi,lo=map(float,(c['open'],c['high'],c['low']))
                        if (lo<=stop if sign==1 else hi>=stop):
                            gross=100*sign*((min(op,stop) if sign==1 else max(op,stop))-entry)/entry; reason='STOP'; break
                        if (hi>=target if sign==1 else lo<=target):
                            gross=.8; reason='TARGET'; break
                except Exception as exc:
                    missing+=1; emit('MISSING',symbol=symbol,observed_at=ts,error_type=type(exc).__name__); break
                cur.execute('''INSERT INTO signals2_paper_stage171(observed_at,symbol,direction,entry_ms,reserved_until_ms,entry_price,stop_price,target_price,gross_pct,exit_reason) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',(ts,symbol,direction,start,end,entry,stop,target,gross,reason))
                added+=cur.rowcount; free=end
                time.sleep(1)
            cur.execute('SELECT direction,gross_pct FROM signals2_paper_stage171 ORDER BY observed_at,symbol,direction')
            history=cur.fetchall()
        conn.commit()
        for side in ('ALL','LONG','SHORT'):
            for cost in (.25,.35):
                vals=[5*(g-cost) for d,g in history if side=='ALL' or d==side]; equity=1000.; peak=equity; dd=0.
                for v in vals:
                    equity+=v; peak=max(peak,equity); dd=max(dd,peak-equity)
                wins=[v for v in vals if v>0]
                emit('RESULT',direction=side,cost_pct=cost,n=len(vals),net_usdt=round(sum(vals),4),virtual_balance=round(equity,4),drawdown=round(dd,4),win_pct=round(100*len(wins)/len(vals),2) if vals else None,mean_win=round(sum(wins)/len(wins),4) if wins else None)
        emit('COMPLETE',added=added,total=len(history),overlap_skipped=overlap,missing=missing,mode='24/7 experimental',live_decisions_changed=False,cutoff='2026-12-02 21:15 UTC',limitations='delayed OHLC simulation; fixed 500 notional; virtual 1000 starting balance; mirrored LONG exploratory; no actual fills; missing candle blocks progress; no capital sizing or confidence calibration')
    except Exception as exc:
        emit('FAIL',error_type=type(exc).__name__,sqlstate=getattr(exc,'pgcode',None))
    finally:
        if conn is not None: conn.close()



def stage172_replay(candles, direction, target_pct, stop_pct, trailing=False):
    import math
    sign = 1 if direction == 'LONG' else -1
    bars = [tuple(map(float,(c['open'],c['high'],c['low'],c['close']))) for c in candles]
    if not bars or any(not all(math.isfinite(v) and v>0 for v in b) or not b[2]<=min(b[0],b[3])<=max(b[0],b[3])<=b[1] for b in bars):
        raise ValueError('invalid OHLC')
    entry=bars[0][0]; stop=-stop_pct; mfe=0.; mae=0.
    for op,hi,lo,cl in bars:
        opening=100*sign*(op/entry-1)
        favorable=100*sign*((hi if sign==1 else lo)/entry-1)
        adverse=100*sign*((lo if sign==1 else hi)/entry-1)
        # Stop first on ambiguous bars. Trailing updates apply only to next bar.
        if adverse<=stop:
            gross=min(opening,stop); reason='STOP'; break
        if target_pct is not None and favorable>=target_pct:
            gross=target_pct; reason='TARGET'; break
        mfe=max(mfe,favorable); mae=min(mae,adverse)
        if trailing and mfe>=.8:
            stop=max(stop,mfe-.5)
    else:
        gross=100*sign*(bars[-1][3]/entry-1); reason='TIME'
    # Full horizon excursions are diagnostics, not attainable exit prices.
    full_mfe=max(0.,max(100*sign*((b[1] if sign==1 else b[2])/entry-1) for b in bars))
    full_mae=min(0.,min(100*sign*((b[2] if sign==1 else b[1])/entry-1) for b in bars))
    return gross,reason,full_mfe,full_mae


def run_stage172_profit():
    import psycopg2
    def emit(label,**data):
        print('STAGE 17.2 PROFIT: '+label+' '+json.dumps(data,default=str),flush=True)
    configs=(('benchmark',.8,1.,False),('protection',.8,.5,False),('balanced',1.,.5,False),('higher',1.5,.5,False),('extended',2.,.5,False),('trailing',None,.5,True))
    conn=None
    try:
        if not DEVELOPMENT_MODE or LIVE_SCANNING_ENABLED: return
        conn=psycopg2.connect(os.environ['SIGNALS2_DATABASE_URL'],connect_timeout=10)
        with conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout='3s'")
            cur.execute("SET LOCAL statement_timeout='30s'")
            cur.execute('SELECT pg_try_advisory_xact_lock(17220261204)')
            if not cur.fetchone()[0]: return
            cur.execute('''CREATE TABLE IF NOT EXISTS signals2_paper_stage172 (
                observed_at timestamptz NOT NULL,symbol text NOT NULL,direction text NOT NULL,
                policy text NOT NULL,gross_pct double precision NOT NULL,exit_reason text NOT NULL,
                mfe_pct double precision NOT NULL,mae_pct double precision NOT NULL,
                PRIMARY KEY(observed_at,symbol,direction,policy))''')
            cur.execute('''SELECT b.observed_at,b.symbol,b.direction,b.entry_ms,b.reserved_until_ms,b.gross_pct
                FROM signals2_paper_stage171 b WHERE NOT EXISTS (
                SELECT 1 FROM signals2_paper_stage172 p WHERE p.observed_at=b.observed_at AND p.symbol=b.symbol AND p.direction=b.direction AND p.policy='benchmark')
                ORDER BY b.observed_at,b.symbol,b.direction LIMIT 6''')
            rows=cur.fetchall(); added=0; missing=0
            for ts,symbol,direction,start,end,baseline in rows:
                try:
                    candles=bitget_market.get_historical_1m_candles(symbol,start,end)
                    if [c['timestamp'] for c in candles]!=list(range(start,end,60000)): raise ValueError('coverage')
                    results=[(name,*stage172_replay(candles,direction,tp,sl,tr)) for name,tp,sl,tr in configs]
                    if abs(results[0][1]-baseline)>1e-6: raise ValueError('benchmark mismatch')
                except Exception as exc:
                    missing+=1; emit('MISSING',symbol=symbol,observed_at=ts,error_type=type(exc).__name__); continue
                for name,gross,reason,mfe,mae in results:
                    cur.execute('''INSERT INTO signals2_paper_stage172 VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',(ts,symbol,direction,name,gross,reason,mfe,mae))
                added+=1; time.sleep(1)
            cur.execute('SELECT policy,gross_pct,mfe_pct,mae_pct FROM signals2_paper_stage172 ORDER BY observed_at,symbol,direction')
            history=cur.fetchall()
        conn.commit()
        for name,*_ in configs:
            subset=[(g,m,a) for p,g,m,a in history if p==name]
            for cost in (.25,.35):
                vals=[5*(g-cost) for g,m,a in subset]; wins=[v for v in vals if v>0]; losses=[v for v in vals if v<0]
                equity=peak=1000.; dd=0.
                for v in vals:
                    equity+=v; peak=max(peak,equity); dd=max(dd,peak-equity)
                n=len(vals)
                emit('RESULT',policy=name,cost_pct=cost,n=n,net_usdt=round(sum(vals),4),mean_net=round(sum(vals)/n,4) if n else None,win_pct=round(100*len(wins)/n,2) if n else None,mean_win=round(sum(wins)/len(wins),4) if wins else None,profit_factor=round(sum(wins)/-sum(losses),4) if losses else None,drawdown=round(dd,4),mean_full_horizon_mfe_pct=round(sum(m for g,m,a in subset)/n,4) if n else None,mean_full_horizon_mae_pct=round(sum(a for g,m,a in subset)/n,4) if n else None,mean_peak_gap_pct=round(sum(m-g for g,m,a in subset)/n,4) if n else None)
        emit('COMPLETE',added=added,missing=missing,live_decisions_changed=False,limitations='matched Stage 17.1 entries only; historical and forward mixed; fixed 500 notional; OHLC stop first; trailing next bar; no actual fills; full horizon peak gap not executable profit; no universe expansion')
    except Exception as exc:
        emit('FAIL',error_type=type(exc).__name__,sqlstate=getattr(exc,'pgcode',None))
    finally:
        if conn is not None: conn.close()


def run_stage161_worker():
    run_stage161_api_probe()
    next_benchmark=0.0
    while True:
        if time.monotonic() >= next_benchmark:
            run_stage17_paper()
            next_benchmark=time.monotonic()+3600
        run_stage171_paper()
        run_stage172_profit()
        time.sleep(300)



def run_stage14_research_sequence():
    run_advanced_validation_dec2026()
    run_profitability_intelligence_dec2026()
    run_memory_optimisation_stage15()
    run_ai_analyst_stage16()


if __name__ == "__main__":
    get_redis_client()

    try:

        development_self_test()

        # One read-only historical audit per process start.
        threading.Thread(target=run_stage14_research_sequence,
                         name="signals2-advanced-validation", daemon=True).start()

        threading.Thread(target=run_stage161_worker, name="signals2-stage161", daemon=True).start()

        if os.environ.get("SIGNALS2_AI_TEST_ON_START", "").strip().lower() == "true":
            run_ai_one_shot_diagnostic()

        if os.environ.get("SIGNALS2_AI_REAL_MARKET_TEST_ON_START", "").strip().lower() == "true":
            run_real_market_ai_diagnostic()

        if os.environ.get("SIGNALS2_STEP412_TEST_ON_START", "").lower().strip() == "true":
            run_step412_batch_memory_diagnostic()

        if os.environ.get("SIGNALS2_STEP411_TEST_ON_START", "").lower().strip() == "true":
            run_step411_historical_diagnostic()

        if os.environ.get("SIGNALS2_PATTERN_MEMORY_TEST_ON_START", "").lower().strip() == "true":
            run_pattern_memory_diagnostic()

        if os.environ.get("SIGNALS2_OUTCOME_TEST_ON_START", "").lower().strip() == "true":
            run_outcome_tracking_diagnostic()

        if os.environ.get("SIGNALS2_OBSERVATION_COLLECTION_TEST_ON_START", "").lower().strip() == "true":
            run_one_off_observation_collection()

        if os.environ.get("SIGNALS2_AUTO_OBSERVATION_TEST_ON_START", "").lower().strip() == "true":
            run_automatic_observation_collector()

        scanner_on_start = (
            os.environ.get("SIGNALS2_CONTROLLED_SCANNER_ON_START", "").lower().strip() == "true"
        )
        scanner_continuous = (
            os.environ.get("SIGNALS2_CONTROLLED_SCANNER_CONTINUOUS", "").lower().strip() == "true"
        )
        hourly_memory_on_start = (
            os.environ.get("SIGNALS2_HOURLY_MEMORY_LOOP_ON_START", "").lower().strip() == "true"
        )

        # In continuous development scanning, keep both learning workers alive
        # in separate daemon threads. The scanner remains on the main thread so
        # an unexpected scanner failure still fails visibly instead of being hidden.
        if scanner_on_start and scanner_continuous and hourly_memory_on_start:
            print(
                "CONTROLLER: STARTING HOURLY MEMORY WORKER "
                "(parallel with continuous controlled scanner)",
                flush=True,
            )
            memory_thread = threading.Thread(
                target=run_hourly_memory_learning_loop,
                name="signals2-hourly-memory",
                daemon=True,
            )
            memory_thread.start()

            print(
                "CONTROLLER: STARTING OUTCOME TRACKER WORKER "
                "(fair recent + backlog quotas; no sends or trades)",
                flush=True,
            )
            outcome_thread = threading.Thread(
                target=run_continuous_outcome_tracking_loop,
                name="signals2-outcome-tracker",
                daemon=True,
            )
            outcome_thread.start()

            run_controlled_market_scanner()

        else:
            if scanner_on_start:
                run_controlled_market_scanner()

            if hourly_memory_on_start:
                run_hourly_memory_learning_loop()

        if os.environ.get("SIGNALS2_MARKET_MEMORY_TEST_ON_START", "").lower().strip() == "true":
            run_market_memory_diagnostic()

        if os.environ.get("SIGNALS2_MEMORY_STORAGE_TEST_ON_START", "").lower().strip() == "true":
            run_memory_storage_diagnostic()

        if os.environ.get("SIGNALS2_MEMORY_SCHEMA_TEST_ON_START", "").lower().strip() == "true":
            run_memory_schema_diagnostic()

        if os.environ.get("SIGNALS2_DATABASE_TEST_ON_START", "").lower().strip() == "true":
            run_read_only_database_diagnostic()

        if os.environ.get("SIGNALS2_INTEGRATION_TEST_ON_START", "").lower().strip() == "true":
            run_read_only_integration_diagnostic()

        if os.environ.get("SIGNALS2_TELEGRAM_TEST_ON_START", "").lower().strip() == "true":
            send_telegram_connection_test()

        # One-shot technical-analysis diagnostic; never sends signals or trades.
        if os.environ.get("SIGNALS2_TECHNICAL_TEST_ON_START", "").lower().strip() == "true":
            print("TECHNICAL DIAGNOSTIC: starting BTCUSDT read-only analysis", flush=True)
            if bitget_market is None or technical_analysis is None:
                print("TECHNICAL DIAGNOSTIC: FAIL (module unavailable)", flush=True)
            else:
                try:
                    frames = ("5m", "15m", "30m", "1H", "4H", "1D")
                    candles = bitget_market.get_multi_timeframe_candles(
                        symbol="BTCUSDT", timeframes=frames, limit=200
                    )
                    counts = {frame: len(candles.get(frame, [])) for frame in frames}
                    print("TECHNICAL DIAGNOSTIC: candle counts " + str(counts), flush=True)
                    if any(counts[frame] < 55 for frame in frames):
                        raise ValueError("Missing or insufficient closed candle history")
                    analysis = technical_analysis.analyze_symbol(
                        symbol="BTCUSDT", multi_timeframe_candles=candles
                    )
                    timeframe_results = analysis.get("timeframes", {})
                    valid = {frame: bool(timeframe_results.get(frame, {}).get("valid")) for frame in frames}
                    alignment = analysis.get("multi_timeframe", {})
                    print("TECHNICAL DIAGNOSTIC: valid timeframes " + str(valid), flush=True)
                    print("TECHNICAL DIAGNOSTIC: alignment " + str(alignment.get("overall")), flush=True)
                    if not all(valid.values()) or alignment.get("valid_timeframes") != len(frames):
                        raise ValueError("Technical analysis did not validate all timeframes")
                    if analysis.get("price") is None:
                        raise ValueError("No analyzed price")
                    print("TECHNICAL DIAGNOSTIC: PASS", flush=True)
                except Exception as exc:
                    print("TECHNICAL DIAGNOSTIC: FAIL (" + type(exc).__name__ + ")", flush=True)

        # One-shot confidence diagnostic: public candles only; no signals or trades.
        if os.environ.get("SIGNALS2_CONFIDENCE_TEST_ON_START", "").lower().strip() == "true":
            print("CONFIDENCE DIAGNOSTIC: starting read-only BTC/ETH analysis", flush=True)
            if any(module is None for module in (bitget_market, technical_analysis, market_context, confidence_engine)):
                print("CONFIDENCE DIAGNOSTIC: FAIL (required module unavailable)", flush=True)
            else:
                try:
                    frames = ("5m", "15m", "30m", "1H", "4H", "1D")
                    analyses = {}
                    for symbol in ("BTCUSDT", "ETHUSDT"):
                        candles = bitget_market.get_multi_timeframe_candles(
                            symbol=symbol, timeframes=frames, limit=200
                        )
                        counts = {frame: len(candles.get(frame, [])) for frame in frames}
                        print("CONFIDENCE DIAGNOSTIC: " + symbol + " candle counts " + str(counts), flush=True)
                        if any(count < 55 for count in counts.values()):
                            raise ValueError(symbol + " insufficient candle history")
                        analysis = technical_analysis.analyze_symbol(
                            symbol=symbol, multi_timeframe_candles=candles
                        )
                        if not all(analysis.get("timeframes", {}).get(frame, {}).get("valid") for frame in frames):
                            raise ValueError(symbol + " invalid timeframe analysis")
                        analyses[symbol] = analysis
                    full_context = market_context.build_market_context(
                        btc_analysis=analyses["BTCUSDT"],
                        eth_analysis=analyses["ETHUSDT"],
                        all_symbol_analyses=list(analyses.values()),
                    )
                    for direction in ("LONG", "SHORT"):
                        coin_context = market_context.build_coin_market_context(
                            coin_analysis=analyses["BTCUSDT"],
                            btc_analysis=analyses["BTCUSDT"],
                            market_context=full_context,
                            direction=direction,
                        )
                        result = confidence_engine.calculate_final_confidence(
                            symbol="BTCUSDT", direction=direction,
                            technical_analysis=analyses["BTCUSDT"],
                            market_context=coin_context,
                            memory_analysis={"memory_usable": False},
                            ai_result={"available": False},
                        )
                        print("CONFIDENCE DIAGNOSTIC: " + direction + " " + json.dumps({
                            "score": result.get("final_confidence"),
                            "decision": result.get("decision"),
                            "eligible": result.get("eligible"),
                            "components": result.get("component_scores"),
                            "quality": result.get("component_quality"),
                            "gate_reasons": result.get("evidence_gates", {}).get("reasons"),
                            "rejection_reason": result.get("rejection_reason"),
                        }, default=str), flush=True)
                        if result.get("component_scores", {}).get("technical") is None:
                            raise ValueError("No technical score for " + direction)
                        if result.get("component_scores", {}).get("market") is None:
                            raise ValueError("No market score for " + direction)
                        if result.get("eligible") != confidence_engine.signal_is_eligible(result):
                            raise ValueError("Eligibility mismatch for " + direction)
                        if result.get("eligible") and result.get("final_confidence", 0) < MINIMUM_SIGNAL_CONFIDENCE:
                            raise ValueError("Threshold violation for " + direction)
                    print("CONFIDENCE DIAGNOSTIC: PASS (calculation only; no signal sent)", flush=True)
                except Exception as exc:
                    print("CONFIDENCE DIAGNOSTIC: FAIL (" + type(exc).__name__ + ": " + str(exc) + ")", flush=True)

        # One-shot selector diagnostic: synthetic opportunities only; no messages or trades.
        if os.environ.get("SIGNALS2_SELECTOR_TEST_ON_START", "").lower().strip() == "true":
            print("SELECTOR DIAGNOSTIC: starting synthetic safety checks", flush=True)
            if signal_selector is None:
                print("SELECTOR DIAGNOSTIC: FAIL (module unavailable)", flush=True)
            else:
                try:
                    from datetime import timedelta
                    now = utc_now()

                    def sample(symbol="BTCUSDT", direction="LONG", score=80.0,
                               eligible=True, decision="ELIGIBLE", gate_passed=True,
                               observed_at=None):
                        return {
                            "symbol": symbol, "direction": direction,
                            "current_price": 100.0,
                            "observed_at": now if observed_at is None else observed_at,
                            "confidence_result": {
                                "final_confidence": score, "eligible": eligible,
                                "decision": decision,
                                "evidence_gates": {"passed": gate_passed,
                                                   "reasons": [] if gate_passed else ["Synthetic gate failure"]},
                            },
                        }

                    checks = []
                    def check(name, condition):
                        checks.append((name, bool(condition)))
                        print("SELECTOR DIAGNOSTIC: " + name + " " +
                              ("PASS" if condition else "FAIL"), flush=True)

                    evaluate = signal_selector.evaluate_opportunity
                    check("below 80 rejected", not evaluate(sample(score=79.99), now=now)["selected"])
                    check("exactly 80 eligible", evaluate(sample(score=80.0), now=now)["selected"])
                    check("engine ineligible rejected", not evaluate(sample(eligible=False), now=now)["selected"])
                    check("contradictory decision rejected", not evaluate(sample(decision="REJECTED"), now=now)["selected"])
                    check("failed evidence gate rejected", not evaluate(sample(gate_passed=False), now=now)["selected"])
                    missing = sample()
                    missing.pop("observed_at")
                    check("missing timestamp rejected", not evaluate(missing, now=now)["selected"])
                    check("stale opportunity rejected", not evaluate(
                        sample(observed_at=now - timedelta(seconds=181)), now=now)["selected"])
                    check("cooldown rejected", not evaluate(
                        sample(), recent_signal_times={"BTCUSDT:LONG": now}, now=now)["selected"])
                    batch = signal_selector.select_signals(
                        [sample(score=76), sample(score=80)], now=now)
                    check("same-batch duplicate rejected", batch["selected_count"] == 1 and
                          batch["rejected_count"] == 1 and
                          batch["selected"][0]["confidence_result"]["final_confidence"] == 80)
                    check("opposite directions distinct", signal_selector.select_signals(
                        [sample(direction="LONG"), sample(direction="SHORT")], now=now)["selected_count"] == 2)
                    passed = sum(result for _, result in checks)
                    print("SELECTOR DIAGNOSTIC: " + ("PASS" if passed == len(checks) else "FAIL") +
                          " (" + str(passed) + "/" + str(len(checks)) +
                          "; synthetic only; no signal sent)", flush=True)
                except Exception as exc:
                    print("SELECTOR DIAGNOSTIC: FAIL (" + type(exc).__name__ + ": " + str(exc) + ")", flush=True)

        # One-shot formatter diagnostic: synthetic data only; no Telegram calls or trades.
        if os.environ.get("SIGNALS2_FORMATTER_TEST_ON_START", "").lower().strip() == "true":
            print("FORMATTER DIAGNOSTIC: starting synthetic approval checks", flush=True)
            if telegram_formatter is None:
                print("FORMATTER DIAGNOSTIC: FAIL (module unavailable)", flush=True)
            else:
                try:
                    now = utc_now()

                    def formatter_sample(score=80.0, selected=True, eligible=True,
                                         decision="ELIGIBLE", gate_passed=True):
                        return {
                            "symbol": "BTCUSDT", "direction": "LONG",
                            "entry_price": 67452.30, "observed_at": now,
                            "selector_status": "SELECTED" if selected else "NOT_SELECTED",
                            "confidence_result": {
                                "final_confidence": score, "eligible": eligible,
                                "decision": decision,
                                "evidence_gates": {"passed": gate_passed,
                                                   "reasons": [] if gate_passed else ["Synthetic failure"]},
                            },
                        }

                    checks = []

                    def formatter_check(name, condition):
                        passed = bool(condition)
                        checks.append(passed)
                        print("FORMATTER DIAGNOSTIC: " + name + " " +
                              ("PASS" if passed else "FAIL"), flush=True)

                    build = telegram_formatter.build_signal_message_record
                    good = build(formatter_sample())
                    message = good.get("message") or ""
                    formatter_check("approved 80 ready", good.get("ready") is True)
                    formatter_check("basic message fields", all(part in message for part in (
                        "TRADE SIGNAL", "LONG", "BTCUSDT", "Confidence:", "Time:", "Entry:")))
                    formatter_check("no TP or SL", all(part not in message for part in (
                        "TP1", "TP2", "TP3", "Stop Loss", "Stop-loss", "SL:")))
                    formatter_check("below 80 rejected", build(formatter_sample(score=79.99)).get("ready") is False)
                    formatter_check("unselected rejected", build(formatter_sample(selected=False)).get("ready") is False)
                    formatter_check("engine ineligible rejected", build(formatter_sample(eligible=False)).get("ready") is False)
                    formatter_check("rejected decision rejected", build(formatter_sample(decision="REJECTED")).get("ready") is False)
                    formatter_check("failed evidence gate rejected", build(formatter_sample(gate_passed=False)).get("ready") is False)
                    no_gates = formatter_sample()
                    no_gates["confidence_result"].pop("evidence_gates")
                    formatter_check("missing evidence gates rejected", build(no_gates).get("ready") is False)
                    no_time = formatter_sample()
                    no_time.pop("observed_at")
                    formatter_check("missing timestamp rejected", build(no_time).get("ready") is False)
                    no_price = formatter_sample()
                    no_price["entry_price"] = 0
                    formatter_check("invalid price rejected", build(no_price).get("ready") is False)
                    formatter_check("unselected direct format blocked",
                                    telegram_formatter.format_trade_signal(formatter_sample(selected=False)) is None)
                    formatter_check("no sending enabled", TELEGRAM_SENDING_ENABLED is False)
                    count = sum(checks)
                    print("FORMATTER DIAGNOSTIC: " + ("PASS" if count == len(checks) else "FAIL") +
                          " (" + str(count) + "/" + str(len(checks)) +
                          "; synthetic only; no signal sent)", flush=True)
                except Exception as exc:
                    print("FORMATTER DIAGNOSTIC: FAIL (" + type(exc).__name__ + ": " + str(exc) + ")", flush=True)

        # One-shot read-only market data diagnostic. Does not scan continuously,
        # calculate signals, send Telegram messages, or place trades.
        if os.environ.get("SIGNALS2_BITGET_TEST_ON_START", "").lower().strip() == "true":
            print("BITGET DIAGNOSTIC: starting public read-only test", flush=True)
            if bitget_market is None:
                print("BITGET DIAGNOSTIC: module unavailable", flush=True)
            else:
                try:
                    passed = bitget_market.bitget_public_self_test()
                    print("BITGET DIAGNOSTIC: " + ("PASS" if passed else "FAIL"), flush=True)
                except Exception as exc:
                    # Avoid dumping request URLs or private credentials into logs.
                    print("BITGET DIAGNOSTIC: FAIL (" + type(exc).__name__ + ")", flush=True)


    except KeyboardInterrupt:

        print(
            "\nStopped.",
            flush=True,
        )

    except Exception:

        print(
            "\nDEVELOPMENT SELF TEST ERROR:",
            flush=True,
        )

        traceback.print_exc()
