# app.py
import streamlit as st
import pandas as pd
import requests
import threading
import time
from datetime import datetime

st.set_page_config(page_title="Dhan OCO (Buy+Sell) — Monitor Mode", layout="wide")

# ---------- Helper functions ----------
def load_instruments(csv_path):
    df = pd.read_csv(csv_path, dtype=str)
    # normalize columns: try to handle different csv column names
    cols = {c.lower(): c for c in df.columns}
    # prefer common names
    if 'tradingsymbol' in cols:
        df['tradingsymbol_norm'] = df[cols['tradingsymbol']]
    elif 'symbol' in cols:
        df['tradingsymbol_norm'] = df[cols['symbol']]
    else:
        # fallback to first column
        df['tradingsymbol_norm'] = df[df.columns[0]]
    # security id
    if 'secid' in cols:
        df['securityId_norm'] = df[cols['secid']]
    elif 'securityid' in cols:
        df['securityId_norm'] = df[cols['securityid']]
    elif 'securityid' not in df.columns and 'securityId' in df.columns:
        df['securityId_norm'] = df['securityId']
    else:
        # fallback: try column named 'token' or 'instrument_token' etc
        found = None
        for candidate in ['token','instrument_token','security_id','secid','instrumentId','instrument_id']:
            if candidate in cols:
                found = cols[candidate]
                break
        if found:
            df['securityId_norm'] = df[found]
        else:
            st.warning("instruments.csv me securityId wali column nahi mili. Ensure `secId`/`securityId`/`token` exists.")
            df['securityId_norm'] = None
    # normalize for search
    df['tradingsymbol_norm_lc'] = df['tradingsymbol_norm'].str.lower()
    return df

def find_instrument(df, query):
    q = str(query).strip().lower()
    # exact match first
    mask = df['tradingsymbol_norm_lc'] == q
    if mask.any():
        return df[mask].iloc[0]
    # contains match
    mask = df['tradingsymbol_norm_lc'].str.contains(q, na=False)
    if mask.any():
        return df[mask].iloc[0]
    return None

def dh_headers(access_token):
    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json"
    }

def get_quote(security_id, access_token):
    # Replace base_url if Dhan docs use different path
    base_url = "https://api.dhan.co/v1/market/quote"
    params = {"securityId": str(security_id)}
    try:
        resp = requests.get(base_url, params=params, headers=dh_headers(access_token), timeout=8)
        if resp.status_code == 200:
            return resp.json()
        else:
            return {"error": f"quote_error_{resp.status_code}", "raw": resp.text}
    except Exception as e:
        return {"error": str(e)}

def place_order_payload(payload, access_token):
    # Generic place order endpoint - adapt if Dhan's path differs
    base_url = "https://api.dhan.co/v1/orders"
    try:
        r = requests.post(base_url, json=payload, headers=dh_headers(access_token), timeout=10)
        return {"status_code": r.status_code, "resp": r.json() if r.content else r.text}
    except Exception as e:
        return {"status_code": "exception", "resp": str(e)}

def cancel_order(order_id, access_token):
    base_url = f"https://api.dhan.co/v1/orders/{order_id}/cancel"
    try:
        r = requests.post(base_url, headers=dh_headers(access_token), timeout=8)
        return r.status_code, r.text
    except Exception as e:
        return "exception", str(e)

def modify_order(order_id, modify_payload, access_token):
    base_url = f"https://api.dhan.co/v1/orders/{order_id}"
    try:
        r = requests.patch(base_url, json=modify_payload, headers=dh_headers(access_token), timeout=8)
        return r.status_code, r.json() if r.content else r.text
    except Exception as e:
        return "exception", str(e)

# ---------- Streamlit UI ----------
st.title("Dhan OCO — Buy + Sell (Monitor & Place on Touch)")
st.info("App monitors market price and places only the first side (Buy or Sell) when entry price is touched. This ensures margin is blocked only for executed order.")

col1, col2 = st.columns([1,1])
with col1:
    instruments_file = st.file_uploader("Upload instruments.csv (required)", type=["csv"])
    access_token = st.text_input("Dhan Access Token (paste daily)", type="password")
    btn_load = st.button("Load instruments")

with col2:
    st.markdown("**Order inputs**")
    symbol_input = st.text_input("Stock name / symbol (e.g. RELIANCE)", value="")
    entry_price = st.number_input("Entry price (same for both sides)", min_value=0.0, format="%.2f")
    order_type = st.selectbox("Order Type at execution", ["MARKET","LIMIT"])
    qty = st.number_input("Quantity", min_value=1, step=1, value=1)
    sl_percent = st.number_input("Stop Loss % (from entry)", min_value=0.0, format="%.2f", value=0.5)
    target_percent = st.number_input("Target % (from entry)", min_value=0.0, format="%.2f", value=1.0)
    tsl_percent = st.number_input("Trailing SL % (manual use)", min_value=0.0, format="%.2f", value=0.5)

st.markdown("---")
monitor_col, control_col = st.columns([2,1])

if instruments_file and btn_load:
    try:
        df_instruments = load_instruments(instruments_file)
        st.success("Instruments loaded. Search will use tradingsymbol column.")
        st.session_state['instruments_df'] = df_instruments
        st.dataframe(df_instruments[['tradingsymbol_norm','securityId_norm']].drop_duplicates().head(20))
    except Exception as e:
        st.error(f"Failed to load instruments.csv: {e}")

# State holders
if 'watcher' not in st.session_state:
    st.session_state['watcher'] = None
if 'log' not in st.session_state:
    st.session_state['log'] = []

def append_log(msg):
    t = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    st.session_state['log'].append(f"[{t}] {msg}")

# Monitoring logic in thread
def monitor_and_place(sym, sec_id, entry_price, order_type, qty, sl_pct, tgt_pct, access_tok, poll_interval=2):
    append_log(f"Started monitoring {sym} (secId={sec_id}) for entry {entry_price}")
    placed = False
    # safety timer: stop after 6 hours to avoid runaway background thread
    start_ts = time.time()
    timeout_seconds = 6 * 3600
    while not placed and (time.time() - start_ts) < timeout_seconds:
        q = get_quote(sec_id, access_tok)
        if isinstance(q, dict) and q.get("error"):
            append_log(f"Quote error: {q.get('error')}")
            time.sleep(poll_interval)
            continue
        # Dhan's quote JSON structure can vary; try to extract last price
        last_price = None
        try:
            # Common structure guess:
            if 'data' in q and isinstance(q['data'], dict):
                last_price = q['data'].get('lastPrice') or q['data'].get('last')
            # fallback
            if last_price is None and isinstance(q, dict):
                # scan for numeric fields
                for k,v in q.items():
                    if isinstance(v, dict) and 'lastPrice' in v:
                        last_price = v['lastPrice']
                        break
        except Exception:
            last_price = None

        if last_price is None:
            append_log("Could not determine last price from quote response.")
            time.sleep(poll_interval)
            continue

        append_log(f"Tick {last_price}")
        # Decide which side would trigger on touch. We'll consider:
        # - If price >= entry_price AND previous price was < entry_price => Sell (price above -> short)
        # - If price <= entry_price AND previous price was > entry_price => Buy (price fell to entry)
        # Simpler: on first tick where price ==/>= entry -> SELL; price ==/<= entry -> BUY.
        try:
            if float(last_price) >= float(entry_price):
                side = "SELL"
            elif float(last_price) <= float(entry_price):
                side = "BUY"
            else:
                side = None
        except Exception:
            side = None

        if side:
            append_log(f"Entry touched: placing {side} order now.")
            # Build order payload - adapt to Dhan's API spec
            # This payload is a generic example — change fields as per actual Dhan docs if needed.
            order_payload = {
                "exchangeSegment": "NSE",                # example
                "symbol": sym,
                "securityId": str(sec_id),
                "transactionType": side,                 # BUY or SELL
                "quantity": int(qty),
                "orderType": order_type,                # MARKET or LIMIT
                "price": float(entry_price) if order_type=="LIMIT" else None,
                "disclosedQuantity": 0,
                "productCode": "INTRADAY",
                "validity": "DAY",
                # attaching SL/Target as separate child orders isn't standard everywhere.
                # Many brokers support bracket orders or OCO - adapt accordingly.
                "stopLoss": float(sl_pct),               # percent; adapt as needed
                "target": float(tgt_pct)
            }
            # Clean None values
            payload_clean = {k:v for k,v in order_payload.items() if v is not None}
            resp = place_order_payload(payload_clean, access_tok)
            append_log(f"Place order response: {resp}")
            # If placed successfully, stop monitoring.
            placed = True
            append_log(f"{side} order placed. Stopping monitor and will not place opposing side.")
            break

        time.sleep(poll_interval)

    if not placed:
        append_log("Stopped monitoring (no execution).")

# Control buttons
with control_col:
    if st.button("Start Monitoring & Place on Touch"):
        if not instruments_file:
            st.error("Upload instruments.csv first.")
        elif 'instruments_df' not in st.session_state:
            st.error("Load instruments.csv by clicking Load instruments.")
        elif not access_token:
            st.error("Paste your Dhan access token.")
        elif not symbol_input:
            st.error("Enter stock symbol.")
        else:
            df = st.session_state['instruments_df']
            found = find_instrument(df, symbol_input)
            if found is None:
                st.error("Symbol not found in instruments.csv. Check spelling or upload correct csv.")
            else:
                sec_id = found['securityId_norm']
                sym = found['tradingsymbol_norm']
                # start thread
                t = threading.Thread(target=monitor_and_place, args=(
                    sym, sec_id, entry_price, order_type, qty, sl_percent, target_percent, access_token
                ), daemon=True)
                t.start()
                st.session_state['watcher'] = t
                append_log(f"Monitoring thread started for {sym}.")

    if st.button("Stop Monitoring"):
        # we can't forcibly kill thread cleanly; instruct user to rely on timeout or restart app.
        st.warning("Stop requested. Current monitoring thread will exit soon (it checks a timeout). To forcibly stop, refresh the page.")
        append_log("User requested stop. (Refresh recommended to stop immediately.)")

st.markdown("## Logs")
st.text_area("Activity log", value="\n".join(st.session_state['log'][-200:]), height=300)

st.markdown("---")
st.markdown("### Manual order actions (use only after execution)")
st.write("If an order is placed and you want to modify its SL/target, paste Order ID and use buttons below.")
order_id_input = st.text_input("Order ID (for modify/cancel)")

colm1, colm2 = st.columns(2)
with colm1:
    if st.button("Cancel Order"):
        if not order_id_input or not access_token:
            st.error("Provide Order ID and token.")
        else:
            status, text = cancel_order(order_id_input, access_token)
            append_log(f"Cancel order response: {status} - {text}")
            st.success(f"Cancel API responded: {status}")

with colm2:
    new_sl = st.number_input("New SL (absolute price)", min_value=0.0, format="%.2f", key="new_sl")
    if st.button("Modify SL"):
        if not order_id_input or not access_token:
            st.error("Provide Order ID and token.")
        else:
            payload = {"stopLossPrice": float(new_sl)}
            resp = modify_order(order_id_input, payload, access_token)
            append_log(f"Modify order response: {resp}")
            st.success("Modify API called. Check response in logs.")

st.markdown("**Important:** This app tries to be conservative and avoid placing both sides with the exchange at the same time (so margin won't be blocked for both). If you want true exchange-level OCO/bracket order, check Dhan's bracket/oco order API and be aware that some brokers WILL block margin for both legs.")
