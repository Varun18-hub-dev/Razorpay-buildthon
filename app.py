import os
from pathlib import Path
import time
import json
import random
import sqlite3
import threading
import urllib.request
import urllib.error
from datetime import datetime
from flask import Flask, jsonify, render_template, render_template_string, request
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass



# Initialize Flask App
app = Flask(__name__)

# Database configuration
DB_FILE = os.path.join(os.path.dirname(__file__), 'payment.db')

# ==============================================================================
# GLOBAL CIRCUIT BREAKER STATE
# ==============================================================================
ACTIVE_GATEWAY = "process_primary"  # "process_primary" (Razorpay) or "process_secondary" (Juspay)
IS_PRIMARY_CRASHING = False          # Chaos toggle for process_primary
PRIMARY_CRASH_UNTIL = 0.0            # Timestamp when simulated crash auto-recovers
CIRCUIT_STATE = "CLOSED"             # "CLOSED", "OPEN", "HALF_OPEN"
SUCCESSFUL_TEST_COUNT = 0            # Consecutive successful probe tests required (needs 3)
LAST_FAILURE_TIME = 0.0              # Timestamp when primary failed or probe test failed
WATCHDOG_LOGS = []                   # In-memory log of AI Watchdog activity
STATE_LOCK = threading.Lock()        # Thread lock for safe state mutations

# ==============================================================================
# DATABASE MANAGEMENT
# ==============================================================================
def get_db_connection():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            gateway_name TEXT NOT NULL,
            status_code INTEGER NOT NULL,
            latency_ms INTEGER NOT NULL,
            is_probe INTEGER DEFAULT 0
        )
    ''')
    conn.commit()
    conn.close()

def log_transaction(gateway_name, status_code, latency_ms, is_probe=0):
    timestamp_str = datetime.now().isoformat()
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO transactions (timestamp, gateway_name, status_code, latency_ms, is_probe) VALUES (?, ?, ?, ?, ?)",
        (timestamp_str, gateway_name, status_code, latency_ms, is_probe)
    )
    conn.commit()
    conn.close()

def get_last_transactions(limit=10):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, timestamp, gateway_name, status_code, latency_ms, is_probe FROM transactions ORDER BY id DESC LIMIT ?",
        (limit,)
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]

def add_watchdog_log(message):
    timestamp = datetime.now().strftime("%H:%M:%S")
    log_entry = f"[{timestamp}] {message}"
    with STATE_LOCK:
        WATCHDOG_LOGS.append(log_entry)
        if len(WATCHDOG_LOGS) > 50:
            WATCHDOG_LOGS.pop(0)
    print(f"[AI WATCHDOG] {message}")

# ==============================================================================
# MOCK GATEWAYS
# ==============================================================================
def process_primary(is_probe=False):
    """Simulates Razorpay Primary Payment Gateway."""
    global IS_PRIMARY_CRASHING, PRIMARY_CRASH_UNTIL
    start_time = time.time()
    gateway_label = "Razorpay (Probe)" if is_probe else "Razorpay"
    
    # Auto-heal simulated crash after 25s outage window
    if IS_PRIMARY_CRASHING and PRIMARY_CRASH_UNTIL > 0 and time.time() >= PRIMARY_CRASH_UNTIL:
        with STATE_LOCK:
            IS_PRIMARY_CRASHING = False
            PRIMARY_CRASH_UNTIL = 0.0
        add_watchdog_log("🏥 Razorpay Primary Gateway auto-recovered from outage (Status: 200 OK).")

    if IS_PRIMARY_CRASHING:
        # Simulate gateway crash: >2000ms latency and 503 error
        simulated_latency_sec = random.uniform(2.0, 2.5)
        time.sleep(simulated_latency_sec)
        actual_latency_ms = int((time.time() - start_time) * 1000)
        return {
            "gateway": gateway_label,
            "status_code": 503,
            "latency_ms": actual_latency_ms,
            "message": "Primary Gateway Unavailable (503)"
        }
    else:
        # Standard behavior: 100-300ms latency and 200 OK
        simulated_latency_sec = random.uniform(0.100, 0.300)
        time.sleep(simulated_latency_sec)
        actual_latency_ms = int((time.time() - start_time) * 1000)
        return {
            "gateway": gateway_label,
            "status_code": 200,
            "latency_ms": actual_latency_ms,
            "message": "Payment Processed Successfully"
        }

def process_secondary(is_probe=False):
    """Simulates Juspay Secondary Payment Gateway."""
    start_time = time.time()
    gateway_label = "Juspay (Probe)" if is_probe else "Juspay"
    
    # Standard behavior: 100-300ms latency and 200 OK
    simulated_latency_sec = random.uniform(0.100, 0.300)
    time.sleep(simulated_latency_sec)
    actual_latency_ms = int((time.time() - start_time) * 1000)
    return {
        "gateway": gateway_label,
        "status_code": 200,
        "latency_ms": actual_latency_ms,
        "message": "Payment Processed Successfully via Secondary"
    }

# ==============================================================================
# BACKGROUND AI WATCHDOG THREAD (Groq / Grok API Integration)
# ==============================================================================
GROQ_BACKOFF_UNTIL = 0.0
XAI_BACKOFF_UNTIL = 0.0

def call_groq_api(prompt, system_instruction="", json_mode=False):
    """
    Calls Groq Cloud API (groq.com) using standard urllib.request.
    Supports API keys starting with 'gsk_...'
    Environment Variables: GROQ_API_KEY, GROK_API_KEY, or XAI_API_KEY
    """
    global GROQ_BACKOFF_UNTIL
    raw_key = (os.environ.get("GROQ_API_KEY") or os.environ.get("GROK_API_KEY") or os.environ.get("XAI_API_KEY") or "").strip().strip('"').strip("'")
    
    if not raw_key or not raw_key.startswith("gsk_"):
        return None

    if time.time() < GROQ_BACKOFF_UNTIL:
        return None

    try:
        url = "https://api.groq.com/openai/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {raw_key}",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
        }
        
        messages = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": "groq/compound-mini",
            "messages": messages,
            "temperature": 0.1
        }

        req = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8'), headers=headers, method='POST')
        with urllib.request.urlopen(req, timeout=10) as response:
            res_body = json.loads(response.read().decode('utf-8'))
            raw_text = res_body['choices'][0]['message']['content'].strip()
            if raw_text.startswith("```"):
                lines = raw_text.splitlines()
                if len(lines) >= 2:
                    raw_text = "\n".join(lines[1:-1] if lines[-1].startswith("```") else lines[1:])
                raw_text = raw_text.replace("```json", "").replace("```", "").strip()
            return raw_text
    except Exception as e:
        status_code = getattr(e, "code", None) or getattr(e, "status", None)
        err_str = str(e)
        if status_code == 429 or "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
            GROQ_BACKOFF_UNTIL = time.time() + 600.0
            add_watchdog_log("⚠️ Groq API Rate Limit (429). Pausing Groq API calls for 10 min.")
        elif status_code in (401, 403) or "401" in err_str or "403" in err_str:
            GROQ_BACKOFF_UNTIL = time.time() + 600.0
            add_watchdog_log("⚠️ Groq API Key Invalid/Unauthorized (HTTP 401). Pausing Groq API calls for 10 min.")
        else:
            add_watchdog_log(f"Groq API Notice ({e.__class__.__name__}: {e}). Falling back...")
        return None

def call_xai_grok_api(prompt, system_instruction="", json_mode=False):
    """
    Calls xAI Grok API via urllib.request.
    Supports API keys starting with 'xai-...'
    Environment Variables: GROK_API_KEY or XAI_API_KEY
    """
    global XAI_BACKOFF_UNTIL
    raw_key = (os.environ.get("GROK_API_KEY") or os.environ.get("XAI_API_KEY") or "").strip().strip('"').strip("'")
    
    if not raw_key or not raw_key.startswith("xai-"):
        return None

    if time.time() < XAI_BACKOFF_UNTIL:
        return None

    try:
        url = "https://api.x.ai/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {raw_key}",
            "Content-Type": "application/json"
        }
        
        messages = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": "grok-beta",
            "messages": messages,
            "temperature": 0.1
        }

        req = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8'), headers=headers, method='POST')
        with urllib.request.urlopen(req, timeout=10) as response:
            res_body = json.loads(response.read().decode('utf-8'))
            raw_text = res_body['choices'][0]['message']['content'].strip()
            if raw_text.startswith("```"):
                lines = raw_text.splitlines()
                if len(lines) >= 2:
                    raw_text = "\n".join(lines[1:-1] if lines[-1].startswith("```") else lines[1:])
                raw_text = raw_text.replace("```json", "").replace("```", "").strip()
            return raw_text
    except Exception as e:
        status_code = getattr(e, "code", None) or getattr(e, "status", None)
        err_str = str(e)
        if status_code == 429 or "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
            XAI_BACKOFF_UNTIL = time.time() + 60.0
            add_watchdog_log("⚠️ xAI Grok API Rate Limit (429). Pausing xAI API calls for 60s.")
        elif status_code in (401, 403) or "401" in err_str or "403" in err_str:
            XAI_BACKOFF_UNTIL = time.time() + 300.0
            add_watchdog_log(f"⚠️ xAI Grok Key Invalid/Unauthorized (HTTP {status_code or 401}). Pausing calls for 5 min.")
        else:
            add_watchdog_log(f"Grok API Notice ({e.__class__.__name__}: {e}). Falling back...")
        return None

def run_ai_analysis():
    """
    Invokes Groq API or xAI Grok API to analyze recent
    transactions and recommend circuit breaker state transitions.
    """
    global ACTIVE_GATEWAY, CIRCUIT_STATE, SUCCESSFUL_TEST_COUNT, LAST_FAILURE_TIME
    
    recent_logs = get_last_transactions(10)
    
    with STATE_LOCK:
        current_state = CIRCUIT_STATE
        current_gateway = ACTIVE_GATEWAY
        test_count = SUCCESSFUL_TEST_COUNT
        last_fail_elapsed = time.time() - LAST_FAILURE_TIME

    system_instruction = "You are an AI Payment Circuit Breaker Watchdog monitoring transaction metrics."
    user_prompt = f"""
Current System State:
- Circuit State: {current_state}
- Active Gateway: {current_gateway}
- Consecutive Probe Success Count: {test_count}/3
- Seconds Since Last Primary Failure: {last_fail_elapsed:.1f}s

Recent 10 Transactions Log (JSON):
{recent_logs}

Rules for Circuit Breaker:
1. If state is CLOSED: Check if recent primary gateway (Razorpay) transactions are failing with status 503 or latency > 2000ms. If failed, recommend switching to process_secondary and opening circuit.
2. If state is OPEN: Check if 30 seconds have passed since last failure. If >30s, recommend transitioning to HALF_OPEN to initiate probe testing.
3. If state is HALF_OPEN: Analyze recent probe test requests to Razorpay.
   - If test succeeded (200 status, <1000ms latency), increment success count. If 3 consecutive tests succeed, recommend switching back to process_primary and resetting state to CLOSED.
   - If test failed (503 status or >2000ms latency), recommend resetting to OPEN and resetting 30s timer.

Respond in exact JSON format:
{{
  "analysis": "<brief summary>",
  "target_circuit_state": "CLOSED" | "OPEN" | "HALF_OPEN",
  "target_active_gateway": "process_primary" | "process_secondary",
  "reset_timer": true | false
}}
"""

    # 1. Try Groq Cloud API (gsk_...)
    groq_res = call_groq_api(user_prompt, system_instruction, json_mode=True)
    if groq_res:
        try:
            result = json.loads(groq_res)
            add_watchdog_log(f"Groq Cloud AI Watchdog: {result.get('analysis')}")
            return result
        except Exception:
            pass

    # 2. Try xAI Grok API (xai-...)
    xai_res = call_xai_grok_api(user_prompt, system_instruction, json_mode=True)
    if xai_res:
        try:
            result = json.loads(xai_res)
            add_watchdog_log(f"xAI Grok Watchdog: {result.get('analysis')}")
            return result
        except Exception:
            pass

    # 3. Fallback Deterministic Engine
    return get_deterministic_analysis(current_state, current_gateway, last_fail_elapsed, recent_logs)


def get_deterministic_analysis(current_state, current_gateway, last_fail_elapsed, recent_logs):
    """Fallback Rule Engine when AI keys are missing or rate limited."""
    result = {
        "analysis": "Deterministic evaluation based on transaction logs",
        "target_circuit_state": current_state,
        "target_active_gateway": current_gateway,
        "reset_timer": False
    }

    if current_state == "CLOSED":
        primary_failures = [t for t in recent_logs[:5] if t['gateway_name'].startswith('Razorpay') and (t['status_code'] != 200 or t['latency_ms'] > 2000)]
        if len(primary_failures) >= 1 or IS_PRIMARY_CRASHING:
            result["target_circuit_state"] = "OPEN"
            result["target_active_gateway"] = "process_secondary"
            result["analysis"] = "Detected primary gateway failure (503/high latency/chaos mode)."

    elif current_state == "OPEN":
        if last_fail_elapsed >= 30.0:
            result["target_circuit_state"] = "HALF_OPEN"
            result["analysis"] = f"30.0s cooling period elapsed ({last_fail_elapsed:.1f}s). Transitioning to HALF_OPEN."

    return result


def watchdog_loop():
    """Background daemon loop running every 10 seconds."""
    global ACTIVE_GATEWAY, CIRCUIT_STATE, SUCCESSFUL_TEST_COUNT, LAST_FAILURE_TIME
    
    time.sleep(3)
    add_watchdog_log("AI Watchdog Thread started. Monitoring payment health every 10s...")
    
    while True:
        try:
            with STATE_LOCK:
                curr_state = CIRCUIT_STATE
                curr_gateway = ACTIVE_GATEWAY
                last_fail_time = LAST_FAILURE_TIME
                test_count = SUCCESSFUL_TEST_COUNT
                is_crashing = IS_PRIMARY_CRASHING

            add_watchdog_log(f"Running periodic health check (State: {curr_state}, Active Gateway: {curr_gateway})")
            
            recent_logs = get_last_transactions(5)
            has_failures = is_crashing or any(t['gateway_name'].startswith('Razorpay') and (t['status_code'] != 200 or t['latency_ms'] > 2000) for t in recent_logs)

            # Execute AI Watchdog analysis
            analysis = run_ai_analysis()

            target_state = analysis.get("target_circuit_state", curr_state)

            # State machine transition execution
            if curr_state == "CLOSED":
                if target_state == "OPEN" or has_failures:
                    with STATE_LOCK:
                        CIRCUIT_STATE = "OPEN"
                        ACTIVE_GATEWAY = "process_secondary"
                        LAST_FAILURE_TIME = time.time()
                        SUCCESSFUL_TEST_COUNT = 0
                    add_watchdog_log("🚨 CIRCUIT TRIPPED! Switched ACTIVE_GATEWAY -> process_secondary (Juspay). 30s recovery timer started.")

            elif curr_state == "OPEN":
                elapsed = time.time() - last_fail_time
                if elapsed >= 30.0:
                    with STATE_LOCK:
                        CIRCUIT_STATE = "HALF_OPEN"
                        SUCCESSFUL_TEST_COUNT = 0
                    add_watchdog_log(f"⏰ 30 Seconds Elapsed ({elapsed:.1f}s). Transitioned Circuit State -> HALF_OPEN. Initiating primary probe tests...")
                else:
                    add_watchdog_log(f"Circuit OPEN. Using backup gateway (Juspay). Cooling timer: {elapsed:.1f}s / 30s")

            elif curr_state == "HALF_OPEN":
                add_watchdog_log(f"HALF_OPEN Probe Test ({test_count + 1}/3): Sending 1 test request to process_primary...")
                probe_res = process_primary(is_probe=True)
                log_transaction(probe_res['gateway'], probe_res['status_code'], probe_res['latency_ms'], is_probe=1)
                
                if probe_res['status_code'] == 200 and probe_res['latency_ms'] < 1000:
                    with STATE_LOCK:
                        SUCCESSFUL_TEST_COUNT += 1
                        new_count = SUCCESSFUL_TEST_COUNT
                    add_watchdog_log(f"✅ Probe Test #{new_count}/3 Succeeded! (Status: 200, Latency: {probe_res['latency_ms']}ms)")
                    
                    if new_count >= 3:
                        with STATE_LOCK:
                            CIRCUIT_STATE = "CLOSED"
                            ACTIVE_GATEWAY = "process_primary"
                            SUCCESSFUL_TEST_COUNT = 0
                        add_watchdog_log("🎉 PRIMARY GATEWAY FULLY RECOVERED! 3/3 probe tests passed. Reset Circuit Breaker -> CLOSED (Razorpay).")
                else:
                    with STATE_LOCK:
                        CIRCUIT_STATE = "OPEN"
                        SUCCESSFUL_TEST_COUNT = 0
                        LAST_FAILURE_TIME = time.time()
                    add_watchdog_log(f"❌ Probe Test Failed! (Status: {probe_res['status_code']}, Latency: {probe_res['latency_ms']}ms). Reverting to OPEN, 30s timer reset.")

        except Exception as e:
            add_watchdog_log(f"Watchdog Loop Error: {e}")
            
        time.sleep(10)

# ==============================================================================
# FLASK ROUTES
# ==============================================================================
@app.route('/checkout', methods=['POST', 'GET'])
def checkout():
    """
    Lightning-Fast Checkout Route.
    Does NOT call AI API synchronously.
    Executes ACTIVE_GATEWAY immediately, logs to SQLite DB, and returns response.
    """
    with STATE_LOCK:
        target_gateway_name = ACTIVE_GATEWAY
        current_circuit_state = CIRCUIT_STATE

    # Execute active gateway function dynamically
    if target_gateway_name == "process_primary":
        res = process_primary(is_probe=False)
    else:
        res = process_secondary(is_probe=False)

    # Write transaction log to SQLite
    log_transaction(res['gateway'], res['status_code'], res['latency_ms'], is_probe=0)

    return jsonify({
        "status": "success" if res['status_code'] == 200 else "error",
        "gateway_used": res['gateway'],
        "status_code": res['status_code'],
        "latency_ms": res['latency_ms'],
        "message": res['message'],
        "circuit_state": current_circuit_state,
        "timestamp": datetime.now().isoformat()
    }), (200 if res['status_code'] == 200 else 503)

@app.route('/simulate-crash', methods=['POST', 'GET'])
def simulate_crash():
    """Toggles chaos engineering state for process_primary."""
    global IS_PRIMARY_CRASHING, PRIMARY_CRASH_UNTIL
    with STATE_LOCK:
        IS_PRIMARY_CRASHING = not IS_PRIMARY_CRASHING
        new_state = IS_PRIMARY_CRASHING
        if new_state:
            PRIMARY_CRASH_UNTIL = time.time() + 25.0
        else:
            PRIMARY_CRASH_UNTIL = 0.0

    status_msg = "FAILURE MODE ACTIVATED: process_primary returns 503 errors (Auto-recovers in 25s for automated circuit test)." if new_state else "NORMAL MODE RESTORED: process_primary returns 200 OK."
    add_watchdog_log(f"CHAOS TOGGLE: {status_msg}")

    return jsonify({
        "is_primary_crashing": new_state,
        "message": status_msg,
        "active_gateway": ACTIVE_GATEWAY,
        "circuit_state": CIRCUIT_STATE
    })

@app.route('/status', methods=['GET'])
def status():
    """Returns current Circuit Breaker state and metrics."""
    with STATE_LOCK:
        elapsed_fail = time.time() - LAST_FAILURE_TIME if LAST_FAILURE_TIME > 0 else 0
        return jsonify({
            "active_gateway": ACTIVE_GATEWAY,
            "circuit_state": CIRCUIT_STATE,
            "is_primary_crashing": IS_PRIMARY_CRASHING,
            "successful_probe_count": SUCCESSFUL_TEST_COUNT,
            "required_probe_count": 3,
            "seconds_since_last_failure": round(elapsed_fail, 1),
            "watchdog_logs": WATCHDOG_LOGS[-15:]
        })

@app.route('/transactions', methods=['GET'])
def transactions():
    """Returns recent transactions from SQLite DB."""
    limit = request.args.get('limit', 15, type=int)
    logs = get_last_transactions(limit)
    return jsonify(logs)

def generate_smart_fallback_reply(user_message, recent_logs, curr_state, curr_gateway, is_crashing):
    """Generates an accurate, question-aware diagnostic response directly from transaction logs."""
    msg_lower = user_message.lower()
    
    failures_503 = [t for t in recent_logs if t['status_code'] == 503]
    high_latency = [t for t in recent_logs if t['latency_ms'] > 2000]
    total_failures = [t for t in recent_logs if t['status_code'] != 200 or t['latency_ms'] > 2000]
    
    # Question about 503 errors / failures / crashes
    if any(k in msg_lower for k in ["503", "error", "fail", "failure", "crash"]):
        if failures_503 or high_latency or is_crashing:
            count_503 = len(failures_503)
            return (
                f"⚠️ **Yes, 503 errors/failures are logged.**\n\n"
                f"• **503 Errors Logged:** {count_503} in the last {len(recent_logs)} transactions.\n"
                f"• **High Latency (>2000ms):** {len(high_latency)} requests affected.\n"
                f"• **Affected Gateway:** Primary gateway (Razorpay).\n"
                f"• **Current Action:** Circuit Breaker state is `{curr_state}`, routing active checkouts to **{curr_gateway.replace('process_', '').title()}**."
            )
        else:
            return (
                f"✅ **No 503 errors logged recently.**\n\n"
                f"• All {len(recent_logs)} recent transactions completed successfully with HTTP 200 OK.\n"
                f"• **Active Gateway:** {curr_gateway.replace('process_', '').title()} (Circuit State: `{curr_state}`)."
            )

    # Question about latency / response time
    if any(k in msg_lower for k in ["latency", "slow", "speed", "time", "ms"]):
        avg_lat = int(sum(t['latency_ms'] for t in recent_logs) / max(len(recent_logs), 1))
        return (
            f"⏱️ **Latency Diagnostics**\n\n"
            f"• **Average Latency:** {avg_lat} ms across recent transactions.\n"
            f"• **Latency Spikes (>2000ms):** {len(high_latency)} requests.\n"
            f"• **Active Route:** {curr_gateway.replace('process_', '').title()} (Circuit State: `{curr_state}`)."
        )

    # General question (why changed, status summary)
    reply = "⚡ **Gateway Routing Summary**\n\n"
    reply += f"• **State & Route:** `{curr_state}` | Active: **{curr_gateway.replace('process_', '').title()}**\n"
    
    if is_crashing or total_failures:
        reply += "• **Root Cause:** Primary gateway (Razorpay) experienced 503 errors and high latency (>2000ms).\n"
        reply += "• **Automated Action:** Watchdog automatically switched traffic to backup gateway (Juspay) for zero checkout downtime.\n"
        if curr_state == "HALF_OPEN":
            reply += "• **Recovery Phase:** Testing Razorpay recovery with probe requests before switching back."
        elif curr_state == "OPEN":
            reply += "• **Recovery Phase:** 30-second cooldown active. Probes will re-test Razorpay health shortly."
    else:
        reply += "• **Health Status:** Primary gateway (Razorpay) is operating normally (200 OK, low latency)."
        
    return reply

@app.route('/chat', methods=['POST'])
def chat():
    """
    Merchant Diagnostics Chatbot Endpoint.
    Uses Grok API (xAI) or Gemini API to analyze recent 15 transaction logs, CIRCUIT_STATE,
    and ACTIVE_GATEWAY to answer merchant questions.
    """
    data = request.get_json() or {}
    user_message = data.get('message', '').strip()

    if not user_message:
        return jsonify({"error": "Message is required"}), 400

    recent_logs = get_last_transactions(15)
    with STATE_LOCK:
        curr_gateway = ACTIVE_GATEWAY
        curr_state = CIRCUIT_STATE
        is_crashing = IS_PRIMARY_CRASHING
        recent_watchdog_logs = list(WATCHDOG_LOGS[-10:])

    system_instruction = (
        "You are a smart, concise Razorpay Merchant Support AI assistant. "
        "Directly answer the merchant's specific question using the provided transaction logs and circuit breaker state. "
        "CRITICAL RULES:\n"
        "1. Directly answer what the user asked. If they ask 'Are there any 503 errors logged?', specifically answer YES/NO and count the 503 errors. If they ask why gateway changed, explain the switch.\n"
        "2. Keep responses short, direct, and concise (max 2 to 4 bullet points).\n"
        "3. Do NOT repeat a standard template unless a general status summary was requested."
    )

    context_prompt = f"""
System Health Context:
- Current Circuit State: {curr_state}
- Active Gateway Route: {curr_gateway}
- Primary Gateway Chaos Toggle: {'ACTIVE (Failing 503)' if is_crashing else 'NORMAL (200 OK)'}

Last 15 Transaction Logs from SQLite:
{recent_logs}

Recent Watchdog Activity Log:
{recent_watchdog_logs}

Merchant Question:
{user_message}
"""

    # 1. Try Groq Cloud API if gsk_ key present
    groq_reply = call_groq_api(context_prompt, system_instruction)
    if groq_reply:
        return jsonify({"reply": groq_reply})

    # 2. Try xAI Grok API if xai- key present
    xai_reply = call_xai_grok_api(context_prompt, system_instruction)
    if xai_reply:
        return jsonify({"reply": xai_reply})

    # 3. Try Gemini API if valid AIza... key is present
    gemini_api_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip().strip('"').strip("'")
    if gemini_api_key and gemini_api_key.startswith("AIza"):
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=gemini_api_key)
            response = client.models.generate_content(
                model='gemini-2.5-flash',
                contents=context_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction
                )
            )
            return jsonify({"reply": response.text})
        except Exception:
            fallback_reply = generate_smart_fallback_reply(user_message, recent_logs, curr_state, curr_gateway, is_crashing)
            return jsonify({"reply": fallback_reply})

    # 4. Fallback diagnostics logic if no API keys are configured
    fallback_reply = generate_smart_fallback_reply(user_message, recent_logs, curr_state, curr_gateway, is_crashing)
    return jsonify({"reply": fallback_reply})


@app.get('/risk')
def risk_report():
    """Render aggregate historical metrics independently of live simulation state."""
    report = json.loads(Path(__file__).with_name('risk').joinpath('results.json').read_text())
    policy = request.args.get("policy", str(report["target_bps"]))
    options = {"10": "0.10%", "25": "0.25%", "50": "0.50%", "100": "1.00%", "fixed": "Fixed cutoff"}
    if policy not in options:
        return jsonify(error="Unknown review policy"), 400
    rows = []
    for name, model in report["models"].items():
        test = model["test"]
        metrics = test["fixed_threshold"] if policy == "fixed" else test["queues"][policy]
        rows.append(dict(name=name, ap=test["average_precision"], **metrics))
    return render_template("risk.html", report=report, rows=rows, policy=policy, options=options)


@app.route('/')
def index():
    """Renders visual dark-mode monitoring dashboard with floating Merchant Diagnostics Chatbot."""
    dashboard_html = """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>CircuitGuard AI - Dynamic Payment Router</title>
        <link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
        <style>
            :root {
                --bg: #070a12;
                --panel: rgba(18, 26, 44, 0.75);
                --panel-hover: rgba(26, 37, 62, 0.85);
                --border: rgba(255, 255, 255, 0.08);
                --border-bright: rgba(255, 255, 255, 0.15);
                --text: #f1f5f9;
                --text-muted: #94a3b8;
                --accent-green: #10b981;
                --accent-red: #f43f5e;
                --accent-yellow: #f59e0b;
                --accent-blue: #3b82f6;
                --accent-purple: #8b5cf6;
                --glow-blue: rgba(59, 130, 246, 0.25);
                --glow-purple: rgba(139, 92, 246, 0.25);
            }
            * { box-sizing: border-box; margin: 0; padding: 0; }
            body {
                font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
                background-color: var(--bg);
                background-image: 
                    radial-gradient(at 0% 0%, rgba(59, 130, 246, 0.12) 0px, transparent 50%),
                    radial-gradient(at 100% 100%, rgba(139, 92, 246, 0.12) 0px, transparent 50%);
                color: var(--text);
                padding: 32px;
                min-height: 100vh;
                line-height: 1.5;
            }
            .app-container {
                max-width: 1320px;
                margin: 0 auto;
            }

            /* Header Section */
            .header {
                display: flex;
                justify-content: space-between;
                align-items: center;
                margin-bottom: 32px;
                background: var(--panel);
                backdrop-filter: blur(16px);
                border: 1px solid var(--border);
                padding: 20px 28px;
                border-radius: 20px;
                box-shadow: 0 10px 30px -10px rgba(0, 0, 0, 0.5);
            }
            .header-title {
                display: flex;
                align-items: center;
                gap: 14px;
            }
            .logo-icon {
                width: 44px;
                height: 44px;
                background: linear-gradient(135deg, var(--accent-blue), var(--accent-purple));
                border-radius: 12px;
                display: flex;
                align-items: center;
                justify-content: center;
                font-size: 1.4rem;
                box-shadow: 0 4px 15px var(--glow-purple);
            }
            .header h1 { font-size: 1.4rem; font-weight: 700; color: #fff; letter-spacing: -0.02em; }
            .header p { font-size: 0.85rem; color: var(--text-muted); }
            
            /* Status LED Dot */
            .status-pill {
                display: flex;
                align-items: center;
                gap: 8px;
                padding: 8px 16px;
                border-radius: 30px;
                font-size: 0.85rem;
                font-weight: 600;
                background: rgba(15, 23, 42, 0.8);
                border: 1px solid var(--border);
            }
            .led-dot {
                width: 8px;
                height: 8px;
                border-radius: 50%;
                background: var(--accent-green);
                box-shadow: 0 0 10px var(--accent-green);
                animation: pulse 2s infinite;
            }
            .led-dot.failing {
                background: var(--accent-red);
                box-shadow: 0 0 10px var(--accent-red);
            }
            @keyframes pulse {
                0% { transform: scale(0.95); opacity: 0.8; }
                50% { transform: scale(1.15); opacity: 1; }
                100% { transform: scale(0.95); opacity: 0.8; }
            }

            /* Metrics Grid */
            .grid {
                display: grid;
                grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
                gap: 20px;
                margin-bottom: 28px;
            }
            .card {
                background: var(--panel);
                backdrop-filter: blur(16px);
                border: 1px solid var(--border);
                border-radius: 20px;
                padding: 22px;
                transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
                position: relative;
                overflow: hidden;
            }
            .card:hover {
                transform: translateY(-3px);
                border-color: var(--border-bright);
                box-shadow: 0 12px 30px -10px rgba(0, 0, 0, 0.6);
            }
            .card-title {
                font-size: 0.75rem;
                text-transform: uppercase;
                letter-spacing: 0.08em;
                color: var(--text-muted);
                font-weight: 600;
                margin-bottom: 10px;
            }
            .card-value {
                font-size: 1.5rem;
                font-weight: 700;
                color: #fff;
            }
            .badge {
                display: inline-flex;
                align-items: center;
                gap: 6px;
                padding: 6px 14px;
                border-radius: 30px;
                font-size: 0.85rem;
                font-weight: 600;
            }
            .badge-closed { background: rgba(16, 185, 129, 0.15); color: var(--accent-green); border: 1px solid rgba(16, 185, 129, 0.3); }
            .badge-open { background: rgba(244, 63, 94, 0.15); color: var(--accent-red); border: 1px solid rgba(244, 63, 94, 0.3); }
            .badge-half { background: rgba(245, 158, 11, 0.15); color: var(--accent-yellow); border: 1px solid rgba(245, 158, 11, 0.3); }

            /* Actions Bar */
            .actions {
                display: flex;
                gap: 14px;
                margin-bottom: 28px;
                flex-wrap: wrap;
            }
            .btn {
                background: linear-gradient(135deg, #3b82f6, #2563eb);
                color: white;
                border: none;
                padding: 13px 24px;
                border-radius: 14px;
                font-weight: 600;
                cursor: pointer;
                transition: all 0.25s;
                font-size: 0.9rem;
                display: inline-flex;
                align-items: center;
                gap: 8px;
                box-shadow: 0 4px 15px var(--glow-blue);
            }
            .btn:hover {
                transform: translateY(-2px);
                box-shadow: 0 8px 25px var(--glow-blue);
                opacity: 0.95;
            }
            .btn:active { transform: translateY(0); }
            .btn-danger {
                background: linear-gradient(135deg, #f43f5e, #e11d48);
                box-shadow: 0 4px 15px rgba(244, 63, 94, 0.25);
            }
            .btn-danger:hover { box-shadow: 0 8px 25px rgba(244, 63, 94, 0.35); }
            .btn-secondary {
                background: rgba(30, 41, 59, 0.8);
                border: 1px solid var(--border);
                box-shadow: none;
            }
            .btn-secondary:hover { background: rgba(51, 65, 85, 0.9); }

            /* Content Split Grid */
            .content-split {
                display: grid;
                grid-template-columns: 1fr 1fr;
                gap: 24px;
            }
            @media (max-width: 992px) { .content-split { grid-template-columns: 1fr; } }

            .panel-header {
                font-size: 1rem;
                font-weight: 600;
                margin-bottom: 14px;
                color: #fff;
                display: flex;
                align-items: center;
                justify-content: space-between;
            }
            .table-container {
                background: var(--panel);
                backdrop-filter: blur(16px);
                border: 1px solid var(--border);
                border-radius: 20px;
                overflow: hidden;
                height: 440px;
                overflow-y: auto;
            }
            table { width: 100%; border-collapse: collapse; text-align: left; font-size: 0.85rem; }
            th { background: rgba(15, 23, 42, 0.9); padding: 14px 16px; color: var(--text-muted); font-weight: 600; position: sticky; top: 0; backdrop-filter: blur(8px); }
            td { padding: 12px 16px; border-bottom: 1px solid var(--border); }
            tr:last-child td { border-bottom: none; }
            tr:hover td { background: rgba(255, 255, 255, 0.02); }

            .logs-container {
                background: var(--panel);
                backdrop-filter: blur(16px);
                border: 1px solid var(--border);
                border-radius: 20px;
                padding: 18px;
                font-family: 'JetBrains Mono', monospace;
                font-size: 0.8rem;
                height: 440px;
                overflow-y: auto;
            }
            .log-line { margin-bottom: 8px; word-break: break-word; color: #cbd5e1; line-height: 1.6; }

            /* ================================================================== */
            /* FLOATING CHATBOT WIDGET (Toggleable Drawer) */
            /* ================================================================== */
            .chat-trigger-btn {
                position: fixed;
                bottom: 28px;
                right: 28px;
                width: 60px;
                height: 60px;
                border-radius: 30px;
                background: linear-gradient(135deg, var(--accent-blue), var(--accent-purple));
                color: white;
                border: none;
                cursor: pointer;
                display: flex;
                align-items: center;
                justify-content: center;
                font-size: 1.6rem;
                box-shadow: 0 10px 30px var(--glow-purple);
                transition: all 0.3s cubic-bezier(0.175, 0.885, 0.32, 1.275);
                z-index: 9999;
            }
            .chat-trigger-btn:hover {
                transform: scale(1.08) rotate(4deg);
                box-shadow: 0 15px 35px var(--glow-purple);
            }
            .chat-unread-dot {
                position: absolute;
                top: 2px;
                right: 2px;
                width: 14px;
                height: 14px;
                background: var(--accent-green);
                border: 2px solid var(--bg);
                border-radius: 50%;
            }

            /* Floating Chat Modal Box */
            .chat-widget-box {
                position: fixed;
                bottom: 100px;
                right: 28px;
                width: 420px;
                height: 560px;
                background: rgba(15, 23, 42, 0.96);
                backdrop-filter: blur(20px);
                border: 1px solid var(--border-bright);
                border-radius: 24px;
                box-shadow: 0 25px 60px -15px rgba(0, 0, 0, 0.8);
                display: flex;
                flex-direction: column;
                overflow: hidden;
                z-index: 9998;
                opacity: 0;
                transform: translateY(20px) scale(0.95);
                pointer-events: none;
                transition: all 0.3s cubic-bezier(0.16, 1, 0.3, 1);
            }
            .chat-widget-box.active {
                opacity: 1;
                transform: translateY(0) scale(1);
                pointer-events: all;
            }
            .chat-widget-header {
                padding: 16px 20px;
                background: rgba(30, 41, 59, 0.6);
                border-bottom: 1px solid var(--border);
                display: flex;
                align-items: center;
                justify-content: space-between;
            }
            .chat-header-info {
                display: flex;
                align-items: center;
                gap: 12px;
            }
            .chat-avatar {
                width: 36px;
                height: 36px;
                background: linear-gradient(135deg, var(--accent-purple), var(--accent-blue));
                border-radius: 10px;
                display: flex;
                align-items: center;
                justify-content: center;
                font-size: 1.1rem;
            }
            .chat-header-title { font-size: 0.95rem; font-weight: 700; color: #fff; }
            .chat-header-sub { font-size: 0.75rem; color: var(--accent-green); }
            
            .chat-close-btn {
                background: transparent;
                border: none;
                color: var(--text-muted);
                font-size: 1.3rem;
                cursor: pointer;
                padding: 4px;
                transition: color 0.2s;
            }
            .chat-close-btn:hover { color: #fff; }

            .chat-body {
                flex: 1;
                padding: 18px;
                overflow-y: auto;
                display: flex;
                flex-direction: column;
                gap: 12px;
            }
            
            /* Quick suggestion pills */
            .chat-suggestions {
                display: flex;
                gap: 6px;
                padding: 10px 16px;
                overflow-x: auto;
                border-bottom: 1px solid var(--border);
                scrollbar-width: none;
                -ms-overflow-style: none;
            }
            .chat-suggestions::-webkit-scrollbar {
                display: none;
            }
            .suggestion-chip {
                background: rgba(30, 41, 59, 0.7);
                border: 1px solid var(--border);
                color: var(--text-muted);
                padding: 6px 12px;
                border-radius: 20px;
                font-size: 0.75rem;
                white-space: nowrap;
                cursor: pointer;
                transition: all 0.2s;
            }
            .suggestion-chip:hover {
                background: rgba(59, 130, 246, 0.2);
                color: #fff;
                border-color: var(--accent-blue);
            }

            .msg {
                max-width: 86%;
                padding: 12px 16px;
                border-radius: 16px;
                font-size: 0.85rem;
                line-height: 1.45;
                word-break: break-word;
            }
            .msg-user {
                align-self: flex-end;
                background: linear-gradient(135deg, var(--accent-blue), #2563eb);
                color: white;
                border-bottom-right-radius: 4px;
                box-shadow: 0 4px 12px var(--glow-blue);
            }
            .msg-ai {
                align-self: flex-start;
                background: rgba(30, 41, 59, 0.8);
                color: var(--text);
                border: 1px solid var(--border);
                border-bottom-left-radius: 4px;
            }

            .chat-footer {
                padding: 14px;
                background: rgba(15, 23, 42, 0.9);
                border-top: 1px solid var(--border);
                display: flex;
                gap: 10px;
            }
            .chat-footer input {
                flex: 1;
                background: rgba(30, 41, 59, 0.9);
                border: 1px solid var(--border);
                border-radius: 12px;
                padding: 10px 14px;
                color: white;
                font-size: 0.85rem;
                outline: none;
                transition: border 0.2s;
            }
            .chat-footer input:focus { border-color: var(--accent-purple); }
            .chat-send-btn {
                background: linear-gradient(135deg, var(--accent-purple), var(--accent-blue));
                color: white;
                border: none;
                padding: 10px 18px;
                border-radius: 12px;
                font-weight: 600;
                cursor: pointer;
                font-size: 0.85rem;
                transition: opacity 0.2s;
            }
            .chat-send-btn:hover { opacity: 0.9; }

            @media (max-width: 480px) {
                .chat-widget-box {
                    width: calc(100vw - 32px);
                    right: 16px;
                    bottom: 90px;
                }
            }
        </style>
    </head>
    <body>
        <div class="app-container">
            <!-- Header Bar -->
            <div class="header">
                <div class="header-title">
                    <div class="logo-icon">⚡</div>
                    <div>
                        <h1>CircuitGuard AI</h1>
                        <p>Payment gateway simulator &nbsp; · &nbsp; <a style="color:#80baff" href="/risk">Fraud benchmark ↗</a></p>
                    </div>
                </div>
                <div class="status-pill">
                    <div class="led-dot" id="led-indicator"></div>
                    <span id="primary-status-text">Checking System Health...</span>
                </div>
            </div>

            <!-- Metrics Cards Grid -->
            <div class="grid">
                <div class="card">
                    <div class="card-title">Circuit State</div>
                    <div class="card-value" id="state-val">-</div>
                </div>
                <div class="card">
                    <div class="card-title">Active Gateway Route</div>
                    <div class="card-value" id="gateway-val" style="color: var(--accent-blue);">-</div>
                </div>
                <div class="card">
                    <div class="card-title">Half-Open Recovery Progress</div>
                    <div class="card-value" id="probe-val">-</div>
                </div>
                <div class="card">
                    <div class="card-title">Primary Gateway Status</div>
                    <div class="card-value" id="chaos-val">-</div>
                </div>
            </div>

            <!-- Action Controls Bar -->
            <div class="actions">
                <button class="btn" onclick="sendCheckout()">💳 Process Checkout (/checkout)</button>
                <button class="btn btn-secondary" onclick="sendBatchCheckout(5)">⚡ Run 5x Batch Checkouts</button>
                <button class="btn btn-danger" onclick="toggleCrash()">🔥 Toggle Chaos Crash (/simulate-crash)</button>
            </div>

            <!-- Split Panel View -->
            <div class="content-split">
                <div>
                    <div class="panel-header">
                        <span>📊 Recent SQLite Transactions</span>
                    </div>
                    <div class="table-container">
                        <table>
                            <thead>
                                <tr>
                                    <th>ID</th>
                                    <th>Time</th>
                                    <th>Gateway</th>
                                    <th>Status</th>
                                    <th>Latency</th>
                                </tr>
                            </thead>
                            <tbody id="tx-body">
                                <tr><td colspan="5" style="text-align: center;">Loading transactions...</td></tr>
                            </tbody>
                        </table>
                    </div>
                </div>
                <div>
                    <div class="panel-header">
                        <span>🤖 AI Watchdog Activity Stream</span>
                    </div>
                    <div class="logs-container" id="logs-feed">
                        <div class="log-line">Initializing watchdog stream...</div>
                    </div>
                </div>
            </div>
        </div>

        <!-- Floating Chatbot Widget Trigger Button -->
        <button class="chat-trigger-btn" id="chat-trigger-btn" onclick="toggleChatWidget()" title="Open Merchant Diagnostics AI">
            💬
            <div class="chat-unread-dot"></div>
        </button>

        <!-- Floating Chatbot Modal Window -->
        <div class="chat-widget-box" id="chat-widget-box">
            <div class="chat-widget-header">
                <div class="chat-header-info">
                    <div class="chat-avatar">🤖</div>
                    <div>
                        <div class="chat-header-title">Razorpay Diagnostics AI</div>
                        <div class="chat-header-sub">● Online • Powered by Grok AI & Gemini</div>
                    </div>
                </div>
                <button class="chat-close-btn" onclick="toggleChatWidget()">✕</button>
            </div>


            <div class="chat-suggestions">
                <div class="suggestion-chip" onclick="sendQuickPrompt('Why were payments routed to Juspay?')">Why Juspay?</div>
                <div class="suggestion-chip" onclick="sendQuickPrompt('Are there any 503 errors logged?')">Check 503 Errors</div>
                <div class="suggestion-chip" onclick="sendQuickPrompt('Explain the current Circuit Breaker state')">Circuit State Summary</div>
            </div>

            <div class="chat-body" id="chat-messages">
                <div class="msg msg-ai">👋 Hi! I am your Merchant Diagnostics Assistant. Ask me anything about payment routing decisions, 503 errors, or automated failover logs.</div>
            </div>

            <div class="chat-footer">
                <input type="text" id="chat-input" placeholder="Type your message..." onkeydown="if(event.key==='Enter') sendChatMessage()">
                <button class="chat-send-btn" id="chat-send-btn" onclick="sendChatMessage()">Send</button>
            </div>
        </div>

        <script>
            function toggleChatWidget() {
                const box = document.getElementById('chat-widget-box');
                box.classList.toggle('active');
                if (box.classList.contains('active')) {
                    document.getElementById('chat-input').focus();
                }
            }

            function sendQuickPrompt(text) {
                document.getElementById('chat-input').value = text;
                sendChatMessage();
            }

            async function fetchStatus() {
                try {
                    const res = await fetch('/status');
                    const data = await res.json();

                    // Update Circuit State Badge
                    const stateVal = document.getElementById('state-val');
                    let badgeClass = 'badge-closed';
                    if (data.circuit_state === 'OPEN') badgeClass = 'badge-open';
                    if (data.circuit_state === 'HALF_OPEN') badgeClass = 'badge-half';
                    stateVal.innerHTML = `<span class="badge ${badgeClass}">${data.circuit_state}</span>`;

                    // Update Active Gateway
                    document.getElementById('gateway-val').innerText = data.active_gateway === 'process_primary' ? 'Razorpay (Primary)' : 'Juspay (Secondary)';

                    // Update Half-Open Progress
                    document.getElementById('probe-val').innerText = `${data.successful_probe_count} / ${data.required_probe_count} Probe Tests`;

                    // Update Chaos Mode & LED Indicator
                    const led = document.getElementById('led-indicator');
                    const primaryText = document.getElementById('primary-status-text');
                    
                    if (data.is_primary_crashing) {
                        document.getElementById('chaos-val').innerHTML = '<span style="color: var(--accent-red); font-weight: bold;">FAILING (503)</span>';
                        led.className = 'led-dot failing';
                        primaryText.innerText = 'Primary Gateway: CRASHING';
                    } else {
                        document.getElementById('chaos-val').innerHTML = '<span style="color: var(--accent-green); font-weight: bold;">HEALTHY (200 OK)</span>';
                        led.className = 'led-dot';
                        primaryText.innerText = 'Primary Gateway: HEALTHY';
                    }

                    // Update Logs Feed
                    const logsFeed = document.getElementById('logs-feed');
                    logsFeed.innerHTML = data.watchdog_logs.map(l => `<div class="log-line">${l}</div>`).join('');
                    logsFeed.scrollTop = logsFeed.scrollHeight;

                } catch (e) {
                    console.error('Status fetch error:', e);
                }
            }

            async function fetchTransactions() {
                try {
                    const res = await fetch('/transactions?limit=15');
                    const data = await res.json();
                    const txBody = document.getElementById('tx-body');
                    
                    if (data.length === 0) {
                        txBody.innerHTML = '<tr><td colspan="5" style="text-align: center; color: var(--text-muted);">No transactions recorded yet.</td></tr>';
                        return;
                    }

                    txBody.innerHTML = data.map(t => {
                        const statusColor = t.status_code === 200 ? 'var(--accent-green)' : 'var(--accent-red)';
                        const isProbeTag = t.is_probe ? ' <span style="font-size: 0.7rem; color: var(--accent-yellow); font-weight: 600;">(Probe)</span>' : '';
                        const timeStr = t.timestamp.split('T')[1].split('.')[0];
                        return `
                            <tr>
                                <td><span style="color: var(--text-muted); font-family: monospace;">#${t.id}</span></td>
                                <td>${timeStr}</td>
                                <td><strong>${t.gateway_name}</strong>${isProbeTag}</td>
                                <td style="color: ${statusColor}; font-weight: bold;">${t.status_code}</td>
                                <td><span style="font-family: monospace;">${t.latency_ms} ms</span></td>
                            </tr>
                        `;
                    }).join('');
                } catch (e) {
                    console.error('Tx fetch error:', e);
                }
            }

            async function sendCheckout() {
                await fetch('/checkout', { method: 'POST' });
                fetchStatus();
                fetchTransactions();
            }

            async function sendBatchCheckout(count) {
                for (let i = 0; i < count; i++) {
                    await sendCheckout();
                }
            }

            async function toggleCrash() {
                await fetch('/simulate-crash', { method: 'POST' });
                fetchStatus();
            }

            async function sendChatMessage() {
                const input = document.getElementById('chat-input');
                const msg = input.value.trim();
                if (!msg) return;

                appendChatMessage('User', msg);
                input.value = '';

                const sendBtn = document.getElementById('chat-send-btn');
                sendBtn.disabled = true;
                sendBtn.innerText = 'Analyzing...';

                try {
                    const res = await fetch('/chat', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ message: msg })
                    });
                    const data = await res.json();
                    appendChatMessage('AI Support', data.reply || data.error || 'No response received.');
                } catch (e) {
                    appendChatMessage('AI Support', 'Failed to communicate with AI support: ' + e);
                } finally {
                    sendBtn.disabled = false;
                    sendBtn.innerText = 'Send';
                }
            }

            function appendChatMessage(sender, text) {
                const container = document.getElementById('chat-messages');
                const msgDiv = document.createElement('div');
                msgDiv.className = `msg ${sender === 'User' ? 'msg-user' : 'msg-ai'}`;
                msgDiv.innerText = text;
                container.appendChild(msgDiv);
                container.scrollTop = container.scrollHeight;
            }

            // Initial fetch & interval polling
            fetchStatus();
            fetchTransactions();
            setInterval(fetchStatus, 2000);
            setInterval(fetchTransactions, 2000);
        </script>
    </body>
    </html>
    """
    return render_template_string(dashboard_html)



# ==============================================================================
# APP INITIALIZATION & THREAD STARTUP
# ==============================================================================
# Avoid network calls and database writes when running the test suite.
if os.environ.get("CIRCUITGUARD_TESTING") != "1":
    init_db()
    threading.Thread(target=watchdog_loop, daemon=True).start()

import sys
if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

if __name__ == '__main__':
    print("=" * 70)
    print("[+] Starting AI-Powered Payment Circuit Breaker Backend")
    print("[+] URL: http://127.0.0.1:5000")
    print("=" * 70)
    app.run(host='0.0.0.0', port=5000, debug=False)

