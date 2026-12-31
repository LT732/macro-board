# Macro Quant Regime Historical Backtest Report (V3.2.5)

- **Test Window:** `2012-01-03` ถึง `2026-12-31` (3771 วันทำการ / 15.0 ปี)
- **BTC-USD Coverage:** `2014-09-18` ถึง `2026-12-31` (3090 วันทำการ)
- **Anti-Look-Ahead Controls:** Publication Lag = `ON (Point-in-Time Approx)` | Signal Execution = `T+1` | Confirmation Filter = `5D`
- **Asset Returns:** Dividend-adjusted Total Return (`yfinance auto_adjust=True`) + Cash Return from FRED `DGS3MO`

## 1. Regime Distribution (5-State with Transitional ±15)
| Regime | Days | Pct_Time | Episodes | Avg_Stay_Days |
| --- | --- | --- | --- | --- |
| GOLDILOCKS | 429 | 11.40 | 13 | 33.00 |
| REFLATION | 1154 | 30.60 | 17 | 67.90 |
| STAGFLATION | 341 | 9.00 | 10 | 34.10 |
| DEFLATION | 698 | 18.50 | 17 | 41.10 |
| TRANSITIONAL | 1149 | 30.50 | 32 | 35.90 |

## 2. Annualized Geometric Return (%) by Regime (5-State)
| Regime | SPY | QQQ | TLT | GLD | DBC | BTC-USD |
| --- | --- | --- | --- | --- | --- | --- |
| GOLDILOCKS | 21.07 | 23.98 | 9.14 | 22.10 | -10.38 | -34.59 |
| REFLATION | 10.16 | 12.56 | -5.82 | -4.92 | 13.24 | 22.98 |
| STAGFLATION | 0.60 | 5.56 | -10.06 | -3.93 | -17.20 | 28.35 |
| DEFLATION | 15.39 | 26.18 | 6.96 | 20.32 | 8.02 | 50.74 |
| TRANSITIONAL | 20.14 | 23.86 | 1.43 | 4.45 | -2.68 | 217.42 |

## 3. Conditional Max Drawdown (%) by Regime (5-State)
| Regime | SPY | QQQ | TLT | GLD | DBC | BTC-USD |
| --- | --- | --- | --- | --- | --- | --- |
| GOLDILOCKS | -16.73 | -14.28 | -18.17 | -13.87 | -38.82 | -69.04 |
| REFLATION | -23.01 | -32.65 | -37.03 | -31.66 | -18.00 | -74.46 |
| STAGFLATION | -16.68 | -21.65 | -22.68 | -16.06 | -31.36 | -53.64 |
| DEFLATION | -27.75 | -26.42 | -18.58 | -14.96 | -29.06 | -68.11 |
| TRANSITIONAL | -15.13 | -20.06 | -23.18 | -37.03 | -32.16 | -37.84 |

## 4. Worst Single-Episode Drawdown (%) (Stays ≥ 5 Days)
| Regime | SPY | QQQ | TLT | GLD | DBC | BTC-USD |
| --- | --- | --- | --- | --- | --- | --- |
| GOLDILOCKS | -16.73 | -12.75 | -11.93 | -13.87 | -28.28 | -59.13 |
| REFLATION | -23.01 | -32.65 | -28.88 | -24.58 | -16.54 | -70.42 |
| STAGFLATION | -16.68 | -21.65 | -22.68 | -10.84 | -16.16 | -35.31 |
| DEFLATION | -26.67 | -25.18 | -10.33 | -11.69 | -24.62 | -51.86 |
| TRANSITIONAL | -8.67 | -13.56 | -13.91 | -25.80 | -11.98 | -35.51 |

## 5. Conditional Sharpe Ratio (Excess over 3M T-Bill) by Regime (5-State)
| Regime | SPY | QQQ | TLT | GLD | DBC | BTC-USD |
| --- | --- | --- | --- | --- | --- | --- |
| GOLDILOCKS | 0.89 | 0.90 | 0.50 | 0.93 | -0.67 | -0.41 |
| REFLATION | 0.62 | 0.60 | -0.50 | -0.31 | 0.71 | 0.62 |
| STAGFLATION | -0.08 | 0.20 | -0.71 | -0.49 | -1.04 | 0.65 |
| DEFLATION | 0.75 | 1.07 | 0.43 | 1.16 | 0.43 | 0.95 |
| TRANSITIONAL | 1.36 | 1.29 | 0.05 | 0.25 | -0.23 | 2.16 |

## 6. Pure 4-Quadrant Comparison (No Transitional Filter)
| Regime | Days | Pct_Time | Episodes | Avg_Stay_Days |
| --- | --- | --- | --- | --- |
| GOLDILOCKS | 793 | 21.00 | 21 | 37.80 |
| REFLATION | 1547 | 41.00 | 19 | 81.40 |
| STAGFLATION | 480 | 12.70 | 15 | 32.00 |
| DEFLATION | 951 | 25.20 | 21 | 45.30 |

### 4-Quadrant Annualized Return (%)
| Regime | SPY | QQQ | TLT | GLD | DBC | BTC-USD |
| --- | --- | --- | --- | --- | --- | --- |
| GOLDILOCKS | 21.24 | 26.46 | 2.96 | 6.40 | -7.34 | 18.43 |
| REFLATION | 12.52 | 14.77 | -3.12 | -2.29 | 11.04 | 66.40 |
| STAGFLATION | 2.09 | 6.54 | -2.17 | 3.48 | -17.29 | 16.97 |
| DEFLATION | 18.49 | 26.78 | 3.40 | 18.72 | 4.76 | 65.18 |

### 4-Quadrant Conditional Max Drawdown (%)
| Regime | SPY | QQQ | TLT | GLD | DBC | BTC-USD |
| --- | --- | --- | --- | --- | --- | --- |
| GOLDILOCKS | -18.52 | -22.64 | -18.37 | -36.66 | -44.88 | -67.39 |
| REFLATION | -23.01 | -32.65 | -38.03 | -33.49 | -31.46 | -70.42 |
| STAGFLATION | -16.68 | -21.65 | -27.06 | -13.25 | -40.46 | -60.97 |
| DEFLATION | -26.67 | -25.21 | -31.07 | -13.05 | -29.24 | -69.84 |

## 7. Playbook Rotation Strategy vs Benchmarks (Full Period)
| Strategy | Total_Ret_% | CAGR_% | Ann_Vol_% | Sharpe | Sortino | MaxDD_% | Calmar | Switches | Ann_Turnover_% |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Macro Playbook (10bps TC) | 230.20 | 8.31 | 10.26 | 0.66 | 0.85 | -14.55 | 0.57 | 88 | 271.60 |
| SPY Buy & Hold | 646.20 | 14.37 | 16.62 | 0.79 | 0.97 | -33.72 | 0.43 | 0 | 0.00 |
| 60/40 (SPY/TLT) | 268.00 | 9.10 | 10.43 | 0.72 | 0.93 | -27.24 | 0.33 | 0 | 0.00 |
| Equal Weight (SPY/TLT/GLD/DBC) | 140.60 | 6.04 | 9.19 | 0.50 | 0.66 | -19.43 | 0.31 | 0 | 0.00 |
