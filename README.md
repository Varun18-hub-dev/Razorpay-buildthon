# AI-Powered Payment Circuit Breaker & Dynamic Gateway Router

A Python Flask payment orchestration backend with SQLite storage, mock gateways (`Razorpay` primary, `Juspay` backup), chaos engineering simulation, and an **Asynchronous AI Watchdog** powered by the **Google GenAI SDK (`google-genai`)** with a **Half-Open recovery mechanism**.

---

## Features

1. **SQLite Database Storage**: Automatically logs all payment attempts, status codes, latencies, and timestamps into `payment.db`.
2. **Lightning-Fast Non-Blocking `/checkout`**: Does **not** block on Gemini API calls during client checkouts. Returns payment execution results instantly (~100-300ms).
3. **Mock Gateways**:
   - `process_primary` (Razorpay): Normal mode $\rightarrow$ `200 OK`, `100-300ms` latency. Crash mode $\rightarrow$ `503 Error`, `>2000ms` latency.
   - `process_secondary` (Juspay): Backup gateway $\rightarrow$ `200 OK`, `100-300ms` latency.
4. **Chaos Endpoint**: `/simulate-crash` toggles `process_primary` failure state.
5. **Background AI Watchdog Thread (google-genai SDK)**: Runs every 10 seconds in a background thread. Evaluates recent transaction logs, manages circuit state, and calls tools to switch active gateways.
6. **Half-Open Recovery Mechanism**:
   - **CLOSED**: Default state (routing traffic to `Razorpay`).
   - **OPEN**: Primary gateway fails $\rightarrow$ switches `ACTIVE_GATEWAY` to `Juspay` and starts a 30-second cooling timer.
   - **HALF_OPEN**: After 30 seconds, sends 1 probe request to test `Razorpay`.
     - Monitors for **3 consecutive successful probe tests** before permanently switching `ACTIVE_GATEWAY` back to `Razorpay` (transition back to `CLOSED`).
     - If any probe test fails, resets the 30-second timer and reverts to `OPEN`.
7. **Interactive Visual Dashboard (`GET /`)**: Dark-mode web interface to visualize real-time state, execute checkouts, toggle chaos mode, and view live watchdog logs.

---

## Setup & Running Instructions

### 1. Set Up Environment & Install Dependencies

```powershell
# Navigate to project directory
cd "c:\Users\Varun S\OneDrive\Documents\new project"

# Install required Python packages
pip install -r requirements.txt
```

### 2. Set Up Gemini API Key (Optional but Recommended)

Copy `.env.example` to `.env` and set your API key:

```powershell
# Copy template
copy .env.example .env
```

Edit `.env`:
```env
GEMINI_API_KEY=your_actual_gemini_api_key
```

*(Note: If no API key is set, the Watchdog thread uses a built-in deterministic Circuit Breaker rule engine so the server runs smoothly in all environments).*

---

## Execution Command

Run the Flask application:

```powershell
python app.py
```

Open your browser to [http://127.0.0.1:5000](http://127.0.0.1:5000) to view the live interactive monitoring dashboard!

---

## API Endpoints & Curl Examples

### 1. Process a Checkout (Instant execution)
```powershell
curl -X POST http://127.0.0.1:5000/checkout
```

### 2. Toggle Chaos Crash State
```powershell
curl -X POST http://127.0.0.1:5000/simulate-crash
```

### 3. Check System Status & Circuit State
```powershell
curl http://127.0.0.1:5000/status
```

### 4. Fetch Recent Transaction History
```powershell
curl http://127.0.0.1:5000/transactions
```
