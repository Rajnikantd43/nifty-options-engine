# Order-safety review (23 Dec 2026)

Defects found by reading the real-order path and reproduced against a fake broker before fixing.
None was reproduced against Upstox itself. The first round is in `tests/test_order_safety_dec23.py`; a
second reviewer then took that round apart ([below](#second-review)) and found it incomplete.

## First round

| # | Defect | Consequence | Now |
|---|---|---|---|
| 1 | A reply cut off part-way, or an unreadable HTTP 200, was reported as "refused: the order does not exist" | A BUY could be held with no stop and no record; an exit could be sent twice and leave the account short | Reported as uncertain: looked up by tag, never sent again |
| 2 | A BUY whose outcome was unknown and not visible after one second was forgotten until the next restart | Same as above, until the engine restarted | Saved with its stop, looked for on every poll and at shutdown; dropped only after 60 s and 5 clean reads without it |
| 3 | A stop refused once was never placed again | No exchange stop for the rest of the trade | Retried after 2, 4, 8, 16, then every 30 s |
| 4 | A stop the exchange kept rejecting was replaced every 2 s, without halting or telling the owner | An order flood (151 orders in 5 minutes in simulation) | The same back-off; halts new entries and notifies once. The first version missed a stop rejected *after* being seen working (second review, 6) |
| 5 | Positions were read by contract only, so the owner's own delivery position in the same contract could replace the engine's intraday row | An exit sized from the wrong holding | Only the intraday row answers for the engine |
| 6 | A BUY fill reported before its price was booked at Rs 0 | A false profit that closed the trade and ended the day | Booked at the order's limit, the most it can have cost. Sales were missed (second review, 8) |
| 7 | A target reached while the option quote was stale closed the whole paper position without a price | P&L unknown, entries blocked for the day, and the real position fully closed instead of half | A target waits for a quote. Stops and time exits still never wait |
| 8 | After a crash, any program that had reused the old process id stopped the engine from starting | An open position left to its exchange stop | Only another Python process counts |

## Second review

Each was reproduced on the first round's code before it was fixed. Tests:
`tests/test_order_safety_second_review.py`. "Original" means the defect was there before the first round.

| # | Defect | Consequence | From | Now |
|---|---|---|---|---|
| 1 | An exit soon after a fill, while positions did not show the fill yet, was taken as "already flat" after three reads (6 s) | The stop was cancelled and the record closed with the position still held: no stop, nothing managing it | Original | Taken as flat only when the order book shows it too, or after 30 s. The stop stays meanwhile |
| 2 | The owner closes or halves the position in the Upstox app. The engine's stop stayed at the exchange, and after a refused stop the first round's retry placed a new one | A stop with nothing behind it opens a short option position when it triggers. The first round's email even suggested placing a stop by hand, beside the engine's own | Original; retry and email: first round | Holding compared with the broker every 30 s and before a stop is placed again; the exit is sized by the lower of positions and order book. The email says not to place a second stop |
| 3 | The process dies after the exchange has an order and before it is saved, and START cannot read the order book or does not see the order yet | A BUY nobody manages, or a second stop or sell beside the first | Original; the second stop: first round | Every order is saved before it is sent, then looked for by its tag on every poll. A BUY is not sent if it cannot be saved |
| 4 | A sold lot was only in memory when the next stop was sent | After a crash there, a stop for 130 beside the one for 65 | Original | Saved first (same change) |
| 5 | A sell with an unknown outcome was "proven absent" after three looks, 1.5 s at shutdown | A second sell beside the first: short | Original | At least 10 s as well |
| 6 | A stop seen as "validation pending" and rejected afterwards reset the back-off | 76 stop orders in 5 minutes in simulation, no halt, no email | First round | The back-off lasts until a stop has survived a minute |
| 7 | A successful reply with no list in it was read as an empty account or order book; "complete" with nothing filled was read as an end | "Flat" or "never placed" without evidence: the consequences of 1 and 5 | Original | An error, read again |
| 8 | A sale reported before its price was booked at Rs 0 | The whole premium booked as lost | Original | Booked at the last known price, corrected by later fills |
| 9 | Without a fresh quote, exit limits never went below about 65% of the last price seen, and the contract could be unsubscribed once the paper position closed | An option that had halved was never sold | Original | Steps go on to about a third, then start again; the contract stays subscribed |
| 10 | A BUY with an unknown outcome was missing from everything that reads the saved record: watchdog, pre-open gate, order-test script, daily report | "Nothing open" reported with a BUY possibly filled | First round | Counted as exposure and reported |
| 11 | One look 0.3 s after a cancel | A normal slow cancel halted the day's entries, delayed the exit and sent an email | Original | Up to three looks over two seconds |
| 12 | One "ORDER OUTCOME UNKNOWN" email for every lost reply | 97 emails in 10 minutes in simulation | Original; the number: first round's retries | One per side and contract in ten minutes |

After a crash, a BUY that was saved before it was sent keeps its real stop and is managed while its paper
position is restored; it used to be sold at once as "unrecorded". It is still sold at once if the note itself
was lost, and three older crash tests now stage exactly that.

## Randomised fault tests

`tests/test_live_executor_chaos.py` (first round) plays whole trades against a broker that loses replies,
refuses requests, rejects accepted orders, fills in parts and shows new orders late. After every step the
engine must not be short, have more working sells than it holds, or have sent a BUY twice; once the broker
recovers, the position must be protected, or fully closed.

It plays one trade in one process, against a broker whose reads are always current, so it could not see
defects 1 to 5. `tests/test_live_executor_harsh.py` adds late positions (12 s) and order book (8 s), rejection
after acceptance, slow cancels, a stop that fills while being cancelled, half-updated replies, a crash right
after an order, partial paper exits, sales by the owner in the app, forced closes, several trades a day and
the real day limits.

| Code | First simulator | Harsh simulator |
|---|---|---|
| Before 23 Dec | 39 of 400 broke a rule | not run (the test needs the new code) |
| After the first round | 0 of 6,000; 0 of 2,000 at twice the fault rate | **1,150 of 6,000** |
| After the second review | 0 of 6,000; 0 of 2,000 at twice the fault rate | 0 of 20,000; 2 of 5,000 at twice the fault rate |

Both of the last two cleared the engine's stop after the owner's sale, but later than the 120 s the test
allows. Most of the 1,150 come from half-updated replies and sales by the owner. Without those two, late
positions, a late order book and crashes broke 38 of 1,500. The suite runs 200 seeds of each simulator.

The faults are simulated: they show how the engine reacts to them, not how often Upstox produces them.

## Known limits

- **No wait can prove an order never arrived.** A sell missing from the order book for more than 10 s (60 s
  for a BUY) can still be sent twice, or lost. With a 20 s lag, 16 of 2,000 harsh runs broke a rule.
- **Up to 30 s after a sale in the app, longer if reads fail, the engine's stop is still at the exchange.** Cancel
  it in the app before selling, or let the engine exit. The engine may put a cancelled stop back within
  seconds, so sell straight after cancelling.
- Right after a sale in the app, if positions are late and the order book cannot be read twice running, an exit
  at that moment can sell again. The harsh simulator leaves out this one combination (1 run in 10,000).
- A BUY filled in part has no stop until the rest fills or the entry times out (20 s by default).
- The day's loss limit is checked against the engine's own quotes: with no fresh quote it uses the last one.
- An option's quote is dated by its last trade. If it has not traded for 20 s it counts as stale even with a
  live bid, so premium stops, targets and day limits wait. The exchange stop does not.

## Deploying

`executor.py`, `orders.py`, `runner.py` and `settings.py` are covered by the signed pre-open gate, so
deploy outside market hours, restart the engine, and let the gate issue a new PASS. Deploy with no position
open and do not go back to the older code on the same day: it cannot read the new record and would halt.
