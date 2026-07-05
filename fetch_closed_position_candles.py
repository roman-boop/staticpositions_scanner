import os
import sys
import json
import time
import argparse
from datetime import datetime, timezone, timedelta
import pandas as pd
import requests

# Reconfigure stdout to use UTF-8 to handle console printing on Windows
sys.stdout.reconfigure(encoding='utf-8')

# Add current directory to path to import bingx_client and fetch_position_candles
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

try:
    from fetch_position_candles import ExtendedBingxClient, format_timestamp, parse_klines
except ImportError as e:
    print(f"Error: Could not import ExtendedBingxClient from fetch_position_candles.py: {e}")
    sys.exit(1)

def get_fill_time_ms(fill) -> int:
    """Helper to parse trade fill timestamp from multiple formats, including filledTime string."""
    filled_time = fill.get("filledTime")
    if filled_time:
        try:
            # Replace trailing Z if present and parse as ISO format
            dt = datetime.fromisoformat(filled_time.replace("Z", "+00:00"))
            return int(dt.timestamp() * 1000)
        except Exception:
            pass
            
    for k in ["time", "timestamp", "updateTime", "createTime"]:
        val = fill.get(k)
        if val is not None:
            try:
                return int(val)
            except ValueError:
                pass
    return 0

def reconstruct_closed_positions(fills):
    """
    FIFO/LIFO position reconstruction algorithm from transaction fills.
    Supports both Hedge mode (LONG/SHORT) and One-Way mode (BOTH).
    """
    # Sort fills by time ascending
    fills = sorted(fills, key=get_fill_time_ms)
    
    symbol_positions = {}
    closed_positions = []
    
    for fill in fills:
        symbol = fill.get("symbol")
        if not symbol:
            continue
            
        if symbol not in symbol_positions:
            symbol_positions[symbol] = {
                "LONG": {"size": 0.0, "fills": []},
                "SHORT": {"size": 0.0, "fills": []},
                "BOTH": {"size": 0.0, "fills": []}
            }
            
        side = fill.get("side", "").upper() # BUY or SELL
        pos_side = fill.get("positionSide", "").upper() # LONG, SHORT, BOTH or empty
        
        # Fallback to BOTH if positionSide is not provided
        if not pos_side:
            pos_side = "BOTH"
            
        # Determine quantity, price, time, fee, pnl
        qty = float(fill.get("qty", fill.get("quantity", fill.get("amount", 0))))
        price = float(fill.get("price", fill.get("avgPrice", 0)))
        time_ms = get_fill_time_ms(fill)
        fee = abs(float(fill.get("commission", fill.get("fee", 0))))
        
        if qty <= 0:
            continue
            
        # Process Hedge Mode (LONG or SHORT)
        if pos_side in ["LONG", "SHORT"]:
            tracker = symbol_positions[symbol][pos_side]
            is_entry = (pos_side == "LONG" and side == "BUY") or (pos_side == "SHORT" and side == "SELL")
            
            if is_entry:
                tracker["size"] += qty
                tracker["fills"].append(fill)
            else:
                tracker["size"] -= qty
                tracker["fills"].append(fill)
                
                # Check if closed
                if tracker["size"] <= 0.00000001:
                    # Reconstruct closed position
                    entry_fills = [f for f in tracker["fills"] if f.get("side", "").upper() == ("BUY" if pos_side == "LONG" else "SELL")]
                    exit_fills = [f for f in tracker["fills"] if f.get("side", "").upper() == ("SELL" if pos_side == "LONG" else "BUY")]
                    
                    if entry_fills and exit_fills:
                        total_entry_qty = sum(float(f.get("qty", f.get("quantity", 0))) for f in entry_fills)
                        total_exit_qty = sum(float(f.get("qty", f.get("quantity", 0))) for f in exit_fills)
                        
                        avg_entry = sum(float(f.get("price", 0)) * float(f.get("qty", f.get("quantity", 0))) for f in entry_fills) / total_entry_qty
                        avg_exit = sum(float(f.get("price", 0)) * float(f.get("qty", f.get("quantity", 0))) for f in exit_fills) / total_exit_qty
                        
                        total_fee = sum(abs(float(f.get("commission", f.get("fee", 0)))) for f in tracker["fills"])
                        
                        # Realized PNL calculation or parsing
                        total_pnl = sum(float(f.get("realisedPNL", f.get("realizedPnl", f.get("realisedPnl", f.get("pnl", 0))))) for f in exit_fills)
                        if total_pnl == 0:
                            if pos_side == "LONG":
                                total_pnl = (avg_exit - avg_entry) * total_entry_qty - total_fee
                            else:
                                total_pnl = (avg_entry - avg_exit) * total_entry_qty - total_fee
                                
                        closed_positions.append({
                            "symbol": symbol,
                            "side": pos_side,
                            "qty": total_entry_qty,
                            "entry_price": avg_entry,
                            "exit_price": avg_exit,
                            "pnl": total_pnl,
                            "open_time": get_fill_time_ms(entry_fills[0]),
                            "close_time": get_fill_time_ms(exit_fills[-1]),
                            "fee": total_fee
                        })
                    tracker["size"] = 0.0
                    tracker["fills"] = []
                    
        else:
            # Process One-Way Mode (BOTH)
            tracker = symbol_positions[symbol]["BOTH"]
            old_size = tracker["size"]
            fill_qty = qty if side == "BUY" else -qty
            new_size = old_size + fill_qty
            
            tracker["fills"].append(fill)
            tracker["size"] = new_size
            
            # Position closed
            if abs(new_size) <= 0.00000001:
                pos_direction = "LONG" if old_size > 0 else "SHORT"
                entry_side = "BUY" if pos_direction == "LONG" else "SELL"
                exit_side = "SELL" if pos_direction == "LONG" else "BUY"
                
                entry_fills = [f for f in tracker["fills"] if f.get("side", "").upper() == entry_side]
                exit_fills = [f for f in tracker["fills"] if f.get("side", "").upper() == exit_side]
                
                if entry_fills and exit_fills:
                    total_entry_qty = sum(float(f.get("qty", f.get("quantity", 0))) for f in entry_fills)
                    avg_entry = sum(float(f.get("price", 0)) * float(f.get("qty", f.get("quantity", 0))) for f in entry_fills) / total_entry_qty
                    avg_exit = sum(float(f.get("price", 0)) * float(f.get("qty", f.get("quantity", 0))) for f in exit_fills) / total_entry_qty
                    total_fee = sum(abs(float(f.get("commission", f.get("fee", 0)))) for f in tracker["fills"])
                    total_pnl = sum(float(f.get("realisedPNL", f.get("realizedPnl", f.get("realisedPnl", f.get("pnl", 0))))) for f in exit_fills)
                    if total_pnl == 0:
                        if pos_direction == "LONG":
                            total_pnl = (avg_exit - avg_entry) * total_entry_qty - total_fee
                        else:
                            total_pnl = (avg_entry - avg_exit) * total_entry_qty - total_fee
                            
                    closed_positions.append({
                        "symbol": symbol,
                        "side": pos_direction,
                        "qty": total_entry_qty,
                        "entry_price": avg_entry,
                        "exit_price": avg_exit,
                        "pnl": total_pnl,
                        "open_time": get_fill_time_ms(entry_fills[0]),
                        "close_time": get_fill_time_ms(exit_fills[-1]),
                        "fee": total_fee
                    })
                tracker["size"] = 0.0
                tracker["fills"] = []
                
    return closed_positions

def main():
    parser = argparse.ArgumentParser(description="Fetch closed BingX positions and export candle history to Excel.")
    parser.add_argument("--mock", action="store_true", help="Run in mock mode simulating closed positions.")
    parser.add_argument("--config", default="config.json", help="Path to config file.")
    parser.add_argument("--output", default="closed_positions_analysis.xlsx", help="Output Excel filename.")
    args = parser.parse_args()

    # Load credentials
    api_key, api_secret = "", ""
    if not args.mock:
        if os.path.exists(args.config):
            try:
                with open(args.config, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                    api_key = cfg.get("BINGX_API_KEY", "")
                    api_secret = cfg.get("BINGX_API_SECRET", "")
            except Exception as e:
                print(f"Warning: Failed to load config from {args.config}: {e}")
        
        if not api_key or not api_secret:
            print("Error: API credentials are not configured in config.json. Use --mock mode or set credentials.")
            sys.exit(1)

    print("=============================================================")
    print("🚀 BINGX CLOSED POSITIONS CANDLE DATA EXPORTER")
    print(f"Mode: {'MOCK (Simulation)' if args.mock else 'LIVE (BingX VST Account)'}")
    print("=============================================================")

    # Get server time offset and fills
    fills = []
    if args.mock:
        print("Simulating historical transaction fills...")
        now_ms = int(time.time() * 1000)
        
        # Reconstruct mock closed positions:
        # Mock Position 1: BTC-USDT LONG (has full 500 candles)
        # Opened 3 days ago, closed 1 day ago
        btc_open_time = now_ms - (3 * 24 * 3600 * 1000)
        btc_add_time = now_ms - (2 * 24 * 3600 * 1000)
        btc_close_time = now_ms - (1 * 24 * 3600 * 1000)
        
        # Mock Position 2: ETH-USDT SHORT (opened 5 hours ago, closed 3 hours ago)
        eth_open_time = now_ms - (5 * 3600 * 1000)
        eth_close_time = now_ms - (3 * 3600 * 1000)

        fills = [
            # BTC Entries
            {"symbol": "BTC-USDT", "side": "BUY", "positionSide": "LONG", "price": 90100.0, "qty": 0.05, "time": btc_open_time, "fee": 2.7, "realizedPnl": 0.0},
            {"symbol": "BTC-USDT", "side": "BUY", "positionSide": "LONG", "price": 90500.0, "qty": 0.05, "time": btc_add_time, "fee": 2.71, "realizedPnl": 0.0},
            # BTC Exit (closed)
            {"symbol": "BTC-USDT", "side": "SELL", "positionSide": "LONG", "price": 92000.0, "qty": 0.10, "time": btc_close_time, "fee": 5.52, "realizedPnl": 170.0},
            
            # ETH Entries
            {"symbol": "ETH-USDT", "side": "SELL", "positionSide": "SHORT", "price": 3480.0, "qty": 2.0, "time": eth_open_time, "fee": 4.18, "realizedPnl": 0.0},
            # ETH Exit (closed)
            {"symbol": "ETH-USDT", "side": "BUY", "positionSide": "SHORT", "price": 3420.0, "qty": 2.0, "time": eth_close_time, "fee": 4.1, "realizedPnl": 120.0}
        ]
        
        # Initialize client with empty keys for public market requests
        client = ExtendedBingxClient(api_key="", api_secret="")
        client.BASE_URL = "https://open-api-vst.bingx.com"
        client.APIURL = "https://open-api-vst.bingx.com"
    else:
        print("Connecting to BingX VST API...")
        client = ExtendedBingxClient(api_key=api_key, api_secret=api_secret)
        client.BASE_URL = "https://open-api-vst.bingx.com"
        client.APIURL = "https://open-api-vst.bingx.com"
        
        # Query VST server offset (safely wraps network delays)
        offset = client.get_server_time_offset()
        
        # 1. Fetch fills across all symbols using time-based 3-day pagination to avoid VST RPC timeouts
        print("Fetching fill history from VST account (deep 3-day paginated search)...")
        url = '/openApi/swap/v2/trade/fillHistory'
        
        now_ms = int(time.time() * 1000)
        day_ms = 24 * 3600 * 1000
        window_size_ms = 3 * day_ms # 3 days per window
        
        # Go back 90 days total (30 windows) unconditionally to find all possible trades
        for window_idx in range(30):
            window_end = now_ms - (window_idx * window_size_ms)
            window_start = window_end - window_size_ms
            
            print(f"  Window {window_idx+1}: Querying from {format_timestamp(window_start, offset_hours=6)} to {format_timestamp(window_end, offset_hours=6)}")
            
            end_time_ms = window_end
            window_fills_count = 0
            
            # Within this 3-day window, page backward if there are more than 100 fills
            for page in range(10):
                if end_time_ms <= window_start:
                    break
                params = {
                    "timestamp": int(time.time() * 1000) + client.time_offset,
                    "recvWindow": 60000,
                    "limit": 100,
                    "startTime": window_start,
                    "endTime": end_time_ms
                }
                try:
                    res = client._request("GET", url, params)
                    if res.get("code") == 0:
                        page_fills = res.get("data", {}).get("fill_history_orders", [])
                        if not page_fills:
                            break
                        
                        # Only keep fills inside our window
                        page_fills = [f for f in page_fills if get_fill_time_ms(f) >= window_start and get_fill_time_ms(f) <= window_end]
                        if not page_fills:
                            break
                            
                        fills.extend(page_fills)
                        window_fills_count += len(page_fills)
                        
                        min_ts = min(get_fill_time_ms(f) for f in page_fills)
                        if min_ts <= 0:
                            break
                        end_time_ms = min_ts - 1
                        
                        if len(page_fills) < 100:
                            break
                    else:
                        print(f"    API Error: {res.get('msg')} (code: {res.get('code')})")
                        break
                except Exception as e:
                    print(f"    Exception: {e}")
                    break
            
            print(f"    -> Fetched {window_fills_count} fills")
            time.sleep(0.15) # Prevent HTTP 429 rate limit
            
        print(f"Retrieved {len(fills)} transaction fills in total.")

    if not fills:
        print("No trade fills found on the account. Exiting.")
        sys.exit(0)

    # Reconstruct closed positions from fills
    print("Reconstructing closed positions from transaction ledgers...")
    closed_positions = reconstruct_closed_positions(fills)
    print(f"Reconstructed {len(closed_positions)} closed positions.")

    if not closed_positions:
        print("No closed positions could be reconstructed from transaction fills. Exiting.")
        sys.exit(0)

    # Sort closed positions by close time in descending order
    closed_positions = sorted(closed_positions, key=lambda x: x["close_time"], reverse=True)
    
    # Slice to get the last 100 closed positions
    closed_positions = closed_positions[:100]
    print(f"Processing the last {len(closed_positions)} closed positions:")

    summary_list = []
    position_sheets = {}
    stacked_candles = []

    for idx, trade in enumerate(closed_positions):
        symbol = trade["symbol"]
        side = trade["side"]
        qty = trade["qty"]
        entry_price = trade["entry_price"]
        exit_price = trade["exit_price"]
        pnl = trade["pnl"]
        open_time = trade["open_time"]
        close_time = trade["close_time"]
        fee = trade["fee"]
        
        open_time_utc = format_timestamp(open_time, offset_hours=0)
        open_time_local = format_timestamp(open_time, offset_hours=6)
        
        close_time_utc = format_timestamp(close_time, offset_hours=0)
        close_time_local = format_timestamp(close_time, offset_hours=6)

        # Align open time down to 5-minute boundary
        candle_size_ms = 5 * 60 * 1000
        aligned_open_time_ms = (open_time // candle_size_ms) * candle_size_ms
        
        aligned_utc = format_timestamp(aligned_open_time_ms, offset_hours=0)
        aligned_local = format_timestamp(aligned_open_time_ms, offset_hours=6)

        trade_num = idx + 1
        print(f"\n--- Closed Trade #{trade_num}: {symbol} {side} ---")
        print(f"  Closed Qty: {qty} | Entry: {entry_price:.4f} | Exit: {exit_price:.4f} | PnL: {pnl:.2f} USDT")
        print(f"  Open Time (Local):  {open_time_local}  |  Close Time (Local): {close_time_local}")
        print(f"  Aligned Start UTC:  {aligned_utc}  |  Local (UTC+6): {aligned_local}")

        # Fetch candles
        print(f"  Fetching 5-minute candles from aligned entry start time...")
        raw_klines = client.get_klines(symbol, "5m", aligned_open_time_ms, limit=501)
        
        if not raw_klines:
            print(f"  ❌ Failed to retrieve candles for {symbol}. Skipping.")
            continue
            
        df_klines = parse_klines(raw_klines)
        
        if df_klines.empty:
            print(f"  ❌ No valid candles parsed for {symbol}. Skipping.")
            continue
            
        print(f"  ✅ Retrieved {len(df_klines)} candles.")
        
        # Build candles DataFrame
        df_klines = df_klines.sort_values(by="timestamp").reset_index(drop=True)
        df_klines["Candle_Index"] = df_klines.index
        df_klines["Time_UTC"] = df_klines["timestamp"].apply(lambda ts: format_timestamp(ts, offset_hours=0))
        df_klines["Time_Local"] = df_klines["timestamp"].apply(lambda ts: format_timestamp(ts, offset_hours=6))
        
        # Reorder columns
        cols = ["Candle_Index", "Time_UTC", "Time_Local", "open", "high", "low", "close", "volume"]
        df_klines = df_klines[cols]
        
        # Save sheet data (use sequential number prefix to prevent name conflict)
        sheet_name = f"Pos_{trade_num}_{symbol}"[:30].replace("-", "")
        position_sheets[sheet_name] = df_klines
        
        # Prepare stacked candles data
        df_stacked = df_klines.copy()
        df_stacked.insert(0, "Trade_Number", trade_num)
        df_stacked.insert(1, "Symbol", symbol)
        df_stacked.insert(2, "PositionSide", side)
        df_stacked.insert(3, "EntryPrice", entry_price)
        df_stacked.insert(4, "ExitPrice", exit_price)
        df_stacked.insert(5, "RealizedPnL", pnl)
        df_stacked.insert(6, "OpenTime_Local", open_time_local)
        df_stacked.insert(7, "CloseTime_Local", close_time_local)
        stacked_candles.append(df_stacked)

        # Add to summary list
        summary_list.append({
            "Trade Number": trade_num,
            "Symbol": symbol,
            "Side": side,
            "Quantity": qty,
            "Entry Price": entry_price,
            "Exit Price": exit_price,
            "Realized PnL (USDT)": pnl,
            "Open Time (Local)": open_time_local,
            "Close Time (Local)": close_time_local,
            "Open Time (UTC)": open_time_utc,
            "Close Time (UTC)": close_time_utc,
            "Commission Fee": fee,
            "Sheet Name": sheet_name
        })

    print(f"\n💾 Saving Excel file to {args.output}...")
    
    try:
        import openpyxl
        from openpyxl.styles import Font, Alignment, PatternFill, Border, Side as BorderSide
        from openpyxl.utils import get_column_letter

        # Create workbook
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Closed_Positions"
        
        # Set grid lines visible
        ws.views.sheetView[0].showGridLines = True
        
        # Styles definition
        font_header = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        font_body = Font(name="Calibri", size=10)
        
        fill_header = PatternFill(start_color="1F497D", end_color="1F497D", fill_type="solid")
        fill_zebra = PatternFill(start_color="F2F5F8", end_color="F2F5F8", fill_type="solid")
        
        thin_border = Border(
            left=BorderSide(style="thin", color="D9D9D9"),
            right=BorderSide(style="thin", color="D9D9D9"),
            top=BorderSide(style="thin", color="D9D9D9"),
            bottom=BorderSide(style="thin", color="D9D9D9")
        )
        
        current_row = 1
        
        for idx, trade in enumerate(summary_list):
            symbol = trade["Symbol"]
            side = trade["Side"]
            entry_price = trade["Entry Price"]
            open_time_local = trade["Open Time (Local)"]
            open_time_utc = trade["Open Time (UTC)"]
            sheet_name = trade["Sheet Name"]
            
            # Fetch df_klines from position_sheets
            df_klines = position_sheets.get(sheet_name)
            if df_klines is None or df_klines.empty:
                continue
                
            # 1. Write detail row: trade number, symbol, side, entry price, open time (local), open time (utc)
            detail_vals = [
                f"Trade #{idx+1}",
                symbol,
                side,
                entry_price,
                open_time_local,
                open_time_utc
            ]
            
            for col_idx, val in enumerate(detail_vals, start=1):
                cell = ws.cell(row=current_row, column=col_idx, value=val)
                cell.font = font_header
                cell.fill = fill_header
                cell.border = thin_border
                if col_idx in [1, 2, 3]:
                    cell.alignment = Alignment(horizontal="center")
                elif col_idx == 4:
                    cell.alignment = Alignment(horizontal="right")
                    cell.number_format = "0.00"
                else:
                    cell.alignment = Alignment(horizontal="left")
                    
            current_row += 1
            
            # 2. Write candle rows: O, H, L, C
            for c_idx, row_data in df_klines.iterrows():
                candle_vals = [
                    float(row_data["open"]),
                    float(row_data["high"]),
                    float(row_data["low"]),
                    float(row_data["close"])
                ]
                
                is_even = (c_idx % 2 == 0)
                
                for col_idx, val in enumerate(candle_vals, start=1):
                    cell = ws.cell(row=current_row, column=col_idx, value=val)
                    cell.font = font_body
                    cell.border = thin_border
                    cell.alignment = Alignment(horizontal="right")
                    cell.number_format = "0.00"
                    
                    if is_even:
                        cell.fill = fill_zebra
                        
                current_row += 1
                
            # 3. Add blank row
            current_row += 1

        # Autofit column widths
        for col in ws.columns:
            max_len = 0
            col_letter = get_column_letter(col[0].column)
            for cell in col:
                val_str = str(cell.value or '')
                if len(val_str) > max_len:
                    max_len = len(val_str)
            ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 30)
            
        try:
            wb.save(args.output)
            print(f"🎉 Success! Excel database generated at: {os.path.abspath(args.output)}")
        except PermissionError:
            base, ext = os.path.splitext(args.output)
            fallback_name = f"{base}_new{ext}"
            wb.save(fallback_name)
            print(f"⚠️ Warning: '{args.output}' is locked (probably open in Excel).")
            print(f"   Saved results to fallback file: {os.path.abspath(fallback_name)}")
            
    except Exception as e:
        print(f"❌ Error exporting Excel file: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()
