import os
import sys
import time
import openpyxl
import pandas as pd
import numpy as np
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side as BorderSide
from openpyxl.utils import get_column_letter
from openpyxl.formatting.rule import ColorScaleRule

# Reconfigure stdout to use UTF-8 to handle console printing on Windows
sys.stdout.reconfigure(encoding='utf-8')

# Global configuration
INPUT_FILE = "closed_positions_analysis.xlsx"
OUTPUT_FILE = "sltp_optimization_results.xlsx"
INITIAL_DEPOSIT = 1000.0  # Initial account deposit
MARGIN_PCT = 0.1          # Margin per trade is 0.1% of deposit
LEVERAGE = 20             # 20x leverage
COMMISSION_RATE = 0.0005  # 0.05% maker/taker fee (0.1% round-trip)

def parse_excel_positions(filename):
    """
    Parses trade detail rows and their associated 5m candle history from the Excel vertical stacked layout.
    """
    print(f"Reading positions and candle data from {filename}...")
    wb = openpyxl.load_workbook(filename, data_only=True)
    ws = wb.active
    
    trades = []
    current_trade = None
    
    for row_idx in range(1, ws.max_row + 1):
        row_vals = [ws.cell(row=row_idx, column=col_idx).value for col_idx in range(1, 7)]
        val_a = row_vals[0]
        
        # A trade details row starts with "Trade #" in Column A
        if isinstance(val_a, str) and val_a.startswith("Trade #"):
            if current_trade:
                trades.append(current_trade)
                
            current_trade = {
                "trade_num": val_a,
                "symbol": row_vals[1],
                "side": str(row_vals[2]).upper(),
                "entry_price": float(row_vals[3]),
                "open_time_local": row_vals[4],
                "open_time_utc": row_vals[5],
                "candles": []
            }
        elif current_trade and row_vals[0] is not None and row_vals[1] is not None:
            # Candle row: open, high, low, close
            try:
                candle = {
                    "open": float(row_vals[0]),
                    "high": float(row_vals[1]),
                    "low": float(row_vals[2]),
                    "close": float(row_vals[3])
                }
                current_trade["candles"].append(candle)
            except (ValueError, TypeError):
                pass
                
    if current_trade:
        trades.append(current_trade)
        
    print(f"Successfully parsed {len(trades)} trades from Excel database.")
    return trades

def simulate_trade(side, entry_price, candles, sl_pct, tp_pct, leverage, comm_rate):
    """
    Simulates a trade over its 5m candles for a given SL% and TP%.
    Includes leverage and round-trip commission fees.
    """
    sl_price = entry_price * (1.0 - sl_pct) if side == "LONG" else entry_price * (1.0 + sl_pct)
    tp_price = entry_price * (1.0 + tp_pct) if side == "LONG" else entry_price * (1.0 - tp_pct)
    
    for idx, c in enumerate(candles):
        high = c["high"]
        low = c["low"]
        
        if side == "LONG":
            # Check if both hit in the same candle
            if low <= sl_price and high >= tp_price:
                # Conservatively assume SL hit first
                exit_price = sl_price
                reason = "SL"
                break
            elif low <= sl_price:
                exit_price = sl_price
                reason = "SL"
                break
            elif high >= tp_price:
                exit_price = tp_price
                reason = "TP"
                break
        elif side == "SHORT":
            if high >= sl_price and low <= tp_price:
                exit_price = sl_price
                reason = "SL"
                break
            elif high >= sl_price:
                exit_price = sl_price
                reason = "SL"
                break
            elif low <= tp_price:
                exit_price = tp_price
                reason = "TP"
                break
    else:
        # If neither hit, close at the last candle's close price
        exit_price = candles[-1]["close"]
        reason = "END"
        idx = len(candles) - 1
        
    # Calculate price return percentage
    if side == "LONG":
        price_return = (exit_price - entry_price) / entry_price
    else:
        price_return = (entry_price - exit_price) / entry_price
        
    # Subtract round-trip commission fee
    net_return = price_return - (2.0 * comm_rate)
    
    # Apply leverage
    net_pnl_pct = net_return * leverage
    
    return exit_price, idx + 1, reason, net_pnl_pct

def run_optimization(trades, sl_range, tp_range):
    """
    Runs grid search optimization over SL and TP ranges.
    Calculates compounding deposit growth (Margin = MARGIN_PCT of current deposit, Leverage = LEVERAGE).
    """
    print("\nRunning Stop-Loss & Take-Profit optimization grid search...")
    results = []
    
    # Pre-simulate for speed
    total_steps = len(sl_range) * len(tp_range)
    step_count = 0
    start_time = time.time()
    
    for sl_pct in sl_range:
        for tp_pct in tp_range:
            # We start with INITIAL_DEPOSIT for compounding simulation
            deposit = INITIAL_DEPOSIT
            deposit_history = [deposit]
            durations = []
            wins = 0
            losses = 0
            
            for t in trades:
                exit_price, duration, reason, pnl_pct = simulate_trade(
                    t["side"], t["entry_price"], t["candles"],
                    sl_pct, tp_pct, LEVERAGE, COMMISSION_RATE
                )
                
                # Calculate margin in USD (0.1% of current deposit)
                margin_usd = deposit * (MARGIN_PCT / 100.0)
                # Calculate PnL in USD
                pnl_usd = margin_usd * pnl_pct
                
                deposit += pnl_usd
                deposit_history.append(deposit)
                durations.append(duration)
                
                if pnl_usd > 0:
                    wins += 1
                else:
                    losses += 1
                    
            final_deposit = deposit
            deposit_growth_pct = ((final_deposit - INITIAL_DEPOSIT) / INITIAL_DEPOSIT) * 100.0
            win_rate = (wins / len(trades)) * 100.0 if trades else 0.0
            avg_duration = sum(durations) / len(trades) if trades else 0.0
            
            # Calculate Profit Factor based on USD gains/losses
            usd_pnls = [deposit_history[i+1] - deposit_history[i] for i in range(len(trades))]
            gross_profit = sum(p for p in usd_pnls if p > 0)
            gross_loss = abs(sum(p for p in usd_pnls if p < 0))
            profit_factor = gross_profit / gross_loss if gross_loss > 0 else (gross_profit if gross_profit > 0 else 1.0)
            
            # Calculate Max Drawdown based on deposit peak
            peak = INITIAL_DEPOSIT
            max_dd_pct = 0.0
            for dep in deposit_history:
                if dep > peak:
                    peak = dep
                dd_pct = ((peak - dep) / peak) * 100.0
                if dd_pct > max_dd_pct:
                    max_dd_pct = dd_pct
                    
            results.append({
                "sl_pct": sl_pct,
                "tp_pct": tp_pct,
                "final_deposit": final_deposit,
                "total_return": deposit_growth_pct, # We use total_return field to hold the Deposit Growth %
                "win_rate": win_rate,
                "profit_factor": profit_factor,
                "avg_duration": avg_duration,
                "wins": wins,
                "losses": losses,
                "max_drawdown": max_dd_pct
            })
            
    print(f"Optimization completed in {time.time() - start_time:.2f} seconds.")
    return pd.DataFrame(results)

def main():
    if not os.path.exists(INPUT_FILE):
        print(f"Error: Database file {INPUT_FILE} does not exist. Run fetch_closed_position_candles.py first.")
        sys.exit(1)
        
    trades = parse_excel_positions(INPUT_FILE)
    if not trades:
        print("No valid trades found. Exiting.")
        sys.exit(0)
        
    # Define optimization ranges (percentage change of price)
    # SL from 0.1% to 4.0% with step 0.1%
    sl_range = np.arange(0.001, 0.041, 0.001)
    # TP from 0.2% to 10.0% with step 0.2%
    tp_range = np.arange(0.002, 0.102, 0.002)
    
    df_results = run_optimization(trades, sl_range, tp_range)
    
    # Sort to find top performing combinations
    df_sorted = df_results.sort_values(by="total_return", ascending=False).reset_index(drop=True)
    
    print("\n=============================================================")
    print(f"🏆 TOP 5 OPTIMAL SL/TP COMBINATIONS (Leverage {LEVERAGE}x)")
    print(f"Initial Deposit: ${INITIAL_DEPOSIT:.2f} | Margin per trade: {MARGIN_PCT}%")
    print("=============================================================")
    for idx in range(min(5, len(df_sorted))):
        row = df_sorted.iloc[idx]
        print(f"Rank #{idx+1}:")
        print(f"  Stop-Loss:    {row['sl_pct']*100:.2f}% | Take-Profit: {row['tp_pct']*100:.2f}%")
        print(f"  Final Deposit:${row['final_deposit']:.2f} | Deposit Growth: {row['total_return']:.4f}%")
        print(f"  Win Rate:     {row['win_rate']:.1f}% | Profit Factor: {row['profit_factor']:.2f}")
        print(f"  Max Drawdown: {row['max_drawdown']:.2f}% | Avg Duration:  {row['avg_duration']:.1f} candles (5m)")
        print("-------------------------------------------------------------")

    best_opt = df_sorted.iloc[0]
    best_sl = best_opt["sl_pct"]
    best_tp = best_opt["tp_pct"]
    
    # Re-simulate best combination to get trade-by-trade details
    best_trades_detail = []
    deposit = INITIAL_DEPOSIT
    for idx, t in enumerate(trades):
        exit_price, duration, reason, pnl_pct = simulate_trade(
            t["side"], t["entry_price"], t["candles"],
            best_sl, best_tp, LEVERAGE, COMMISSION_RATE
        )
        start_dep = deposit
        margin_usd = start_dep * (MARGIN_PCT / 100.0)
        pnl_usd = margin_usd * pnl_pct
        deposit += pnl_usd
        
        best_trades_detail.append({
            "Trade Number": t["trade_num"],
            "Symbol": t["symbol"],
            "Side": t["side"],
            "Entry Price": t["entry_price"],
            "Exit Price": exit_price,
            "Exit Reason": reason,
            "Duration (5m)": duration,
            "Starting Deposit ($)": start_dep,
            "Margin Used ($)": margin_usd,
            "Leveraged Position ($)": margin_usd * LEVERAGE,
            "PnL ($)": pnl_usd,
            "Ending Deposit ($)": deposit,
            "Net Return (%)": pnl_pct * 100.0
        })
    df_best_details = pd.DataFrame(best_trades_detail)

    # Pivot data for Heatmaps
    df_pivot_data = df_results.copy()
    df_pivot_data["SL (%)"] = (df_pivot_data["sl_pct"] * 100).round(2)
    df_pivot_data["TP (%)"] = (df_pivot_data["tp_pct"] * 100).round(2)
    
    df_heatmap_pnl = df_pivot_data.pivot(index="SL (%)", columns="TP (%)", values="total_return")
    df_heatmap_wr = df_pivot_data.pivot(index="SL (%)", columns="TP (%)", values="win_rate")

    print(f"\n💾 Saving optimization results to {OUTPUT_FILE}...")
    try:
        # Create Excel
        with pd.ExcelWriter(OUTPUT_FILE, engine="openpyxl") as writer:
            # 1. Optimal Combinations Sheet
            df_optimal_summary = df_sorted.copy()
            df_optimal_summary.insert(0, "Rank", df_optimal_summary.index + 1)
            df_optimal_summary["SL (%)"] = (df_optimal_summary["sl_pct"] * 100).round(2)
            df_optimal_summary["TP (%)"] = (df_optimal_summary["tp_pct"] * 100).round(2)
            df_optimal_summary = df_optimal_summary.rename(columns={
                "final_deposit": "Final Deposit ($)",
                "total_return": "Deposit Growth (%)",
                "win_rate": "Win Rate (%)",
                "profit_factor": "Profit Factor",
                "avg_duration": "Avg Duration (5m)",
                "wins": "Wins",
                "losses": "Losses",
                "max_drawdown": "Max Drawdown (%)"
            })
            df_optimal_summary = df_optimal_summary[[
                "Rank", "SL (%)", "TP (%)", "Final Deposit ($)", "Deposit Growth (%)",
                "Win Rate (%)", "Profit Factor", "Avg Duration (5m)", "Wins", "Losses", "Max Drawdown (%)"
            ]]
            df_optimal_summary.head(100).to_excel(writer, sheet_name="Optimal_Combinations", index=False)
            
            # 2. Heatmap PnL Sheet
            df_heatmap_pnl.to_excel(writer, sheet_name="Heatmap_Net_PnL")
            
            # 3. Heatmap Win Rate Sheet
            df_heatmap_wr.to_excel(writer, sheet_name="Heatmap_Win_Rate")
            
            # 4. Best Trade Details Sheet
            df_best_details.to_excel(writer, sheet_name="Optimal_Trades_Detail", index=False)
            
        # Apply Styling with openpyxl
        wb = openpyxl.load_workbook(OUTPUT_FILE)
        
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
        
        # Color Scales for Heatmaps
        color_scale_pnl = ColorScaleRule(
            start_type='num', start_value=float(df_results["total_return"].min()), start_color='FCE4D6',
            mid_type='num', mid_value=0.0, mid_color='FFFFFF',
            end_type='num', end_value=float(df_results["total_return"].max()), end_color='E2EFDA'
        )
        color_scale_wr = ColorScaleRule(
            start_type='num', start_value=float(df_results["win_rate"].min()), start_color='FFFFFF',
            end_type='num', end_value=float(df_results["win_rate"].max()), end_color='E2EFDA'
        )

        for name in wb.sheetnames:
            ws = wb[name]
            ws.views.sheetView[0].showGridLines = True
            
            if name in ["Optimal_Combinations", "Optimal_Trades_Detail"]:
                for col in range(1, ws.max_column + 1):
                    cell = ws.cell(row=1, column=col)
                    cell.font = font_header
                    cell.fill = fill_header
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    cell.border = thin_border
                
                for row in range(2, ws.max_row + 1):
                    is_even = (row % 2 == 0)
                    for col in range(1, ws.max_column + 1):
                        cell = ws.cell(row=row, column=col)
                        cell.font = font_body
                        cell.border = thin_border
                        
                        if col == 1:
                            cell.alignment = Alignment(horizontal="center")
                        elif isinstance(cell.value, (int, float)):
                            cell.alignment = Alignment(horizontal="right")
                        else:
                            cell.alignment = Alignment(horizontal="left")
                            
                        if is_even:
                            cell.fill = fill_zebra
                            
                    if name == "Optimal_Combinations":
                        ws.cell(row=row, column=2).number_format = "0.00%"
                        ws.cell(row=row, column=3).number_format = "0.00%"
                        ws.cell(row=row, column=4).number_format = "$#,##0.00"
                        ws.cell(row=row, column=5).number_format = "0.000%"
                        ws.cell(row=row, column=6).number_format = "0.0%"
                        ws.cell(row=row, column=7).number_format = "0.00"
                        ws.cell(row=row, column=8).number_format = "0.0"
                        ws.cell(row=row, column=11).number_format = "0.00%"
                    elif name == "Optimal_Trades_Detail":
                        ws.cell(row=row, column=4).number_format = "0.00"
                        ws.cell(row=row, column=5).number_format = "0.00"
                        ws.cell(row=row, column=7).number_format = "0.0"
                        ws.cell(row=row, column=8).number_format = "$#,##0.00"
                        ws.cell(row=row, column=9).number_format = "$#,##0.00"
                        ws.cell(row=row, column=10).number_format = "$#,##0.00"
                        
                        # Style PnL Column 11
                        pnl_cell = ws.cell(row=row, column=11)
                        pnl_val = float(pnl_cell.value or 0)
                        if pnl_val > 0:
                            pnl_cell.font = Font(name="Calibri", size=10, bold=True, color="375623")
                        elif pnl_val < 0:
                            pnl_cell.font = Font(name="Calibri", size=10, bold=True, color="C00000")
                        pnl_cell.number_format = "$#,##0.00"
                        
                        ws.cell(row=row, column=12).number_format = "$#,##0.00"
                        ws.cell(row=row, column=13).number_format = "0.00%"
                        
                for col in ws.columns:
                    max_len = 0
                    col_letter = get_column_letter(col[0].column)
                    for cell in col:
                        val_str = str(cell.value or '')
                        if len(val_str) > max_len:
                            max_len = len(val_str)
                    ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 30)
                ws.freeze_panes = "A2"
                
            elif name in ["Heatmap_Net_PnL", "Heatmap_Win_Rate"]:
                for col in range(1, ws.max_column + 1):
                    cell = ws.cell(row=1, column=col)
                    cell.font = font_header
                    cell.fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
                    cell.alignment = Alignment(horizontal="center")
                    cell.border = thin_border
                    if col > 1 and isinstance(cell.value, (int, float)):
                        cell.value = f"TP {cell.value:.1f}%"
                        
                for row in range(2, ws.max_row + 1):
                    cell = ws.cell(row=row, column=1)
                    cell.font = font_header
                    cell.fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
                    cell.alignment = Alignment(horizontal="center")
                    cell.border = thin_border
                    if isinstance(cell.value, (int, float)):
                        cell.value = f"SL {cell.value:.2f}%"
                        
                    for col in range(2, ws.max_column + 1):
                        body_cell = ws.cell(row=row, column=col)
                        body_cell.font = font_body
                        body_cell.border = thin_border
                        body_cell.alignment = Alignment(horizontal="right")
                        if name == "Heatmap_Net_PnL":
                            body_cell.number_format = "0.000%"
                        else:
                            body_cell.number_format = "0.0"
                            
                max_letter = get_column_letter(ws.max_column)
                data_range = f"B2:{max_letter}{ws.max_row}"
                if name == "Heatmap_Net_PnL":
                    ws.conditional_formatting.add(data_range, color_scale_pnl)
                else:
                    ws.conditional_formatting.add(data_range, color_scale_wr)
                    
                ws.column_dimensions["A"].width = 15
                for col_idx in range(2, ws.max_column + 1):
                    col_letter = get_column_letter(col_idx)
                    ws.column_dimensions[col_letter].width = 11
                    
                ws.freeze_panes = "B2"

        try:
            wb.save(OUTPUT_FILE)
            print(f"🎉 Success! Excel optimization report generated at: {os.path.abspath(OUTPUT_FILE)}")
        except PermissionError:
            base, ext = os.path.splitext(OUTPUT_FILE)
            fallback_name = f"{base}_new{ext}"
            wb.save(fallback_name)
            print(f"⚠️ Warning: '{OUTPUT_FILE}' is locked (probably open in Excel).")
            print(f"   Saved results to fallback file: {os.path.abspath(fallback_name)}")
            
    except Exception as e:
        print(f"❌ Error generating Excel results: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()
