# FIX client (`kalshi_fix.cpp`)

FIX is the standard order language exchanges and brokers have used since the 1990s.
Instead of one signed web request per order, you sign once at logon and then send short
`tag=value` messages over the same connection. Kalshi pushes back execution reports
(acknowledged, filled, cancelled, rejected) on that same connection.

```
REST:  POST /portfolio/events/orders  + headers + signature + JSON body   (every order)
FIX:   35=D | 11=<id> | 55=TICKER | 54=1 | 38=10 | 40=2 | 44=0.5600 | 59=3   (signed once at logon)
```

## Access

- Kalshi gives FIX to **Premier tier and above** by default. Below that, logon will be
  refused; ask institutional@kalshi.com.
- Demo host: `fix.demo.kalshi.co:8228`. Production: `mm.fix.elections.kalshi.com:8228`.
- The session is **KalshiNR** (order entry, no retransmission).
- Kalshi allows **one FIX connection per API key**. Don't run two of these with one key.
- It uses the same Ed25519 key as the REST client. Your API key ID is the SenderCompID.

## Build and run

```
g++ -O3 -march=native -flto -std=c++17 kalshi_fix.cpp -o kalshi-fix -lssl -lcrypto
export KALSHI_KEY_ID=<key id> KALSHI_KEY_PATH=<Ed25519 key .pem>    # demo by default

./kalshi-fix --bench TICKER 500 > fix.csv          # same CSV columns as kalshi-fast --bench
python3 ../weather/trader.py --live --gateway ./kalshi-fix   # weather engine over FIX
```

`build_data.py --fix fix.csv ...` adds a "C++ over FIX" bar to the showcase page. Its
`sign_us` column is always 0, because no order is signed after logon.

## What the client does

1. TLS connection, then a Logon (35=A) signed over SendingTime, MsgType, MsgSeqNum,
   SenderCompID and TargetCompID. Logon options: `ResetSeqNumFlag=Y` (required on this
   session), `UseDollars=Y` (prices like `0.5600`), `CancelOrdersOnDisconnect=Y`,
   `EnableIocCancelReport=Y` (an IOC always ends with a final report).
2. Heartbeats every 30 s when idle, and answers Kalshi's TestRequests.
3. Orders are NewOrderSingle (35=D); cancels are OrderCancelRequest (35=F). It waits for
   the matching ExecutionReport (35=8): the final one for IOC/FOK, the acknowledgement for
   resting orders.
4. If the connection drops while an order is in flight, the gateway reports `UNKNOWN`
   with the order's ClOrdID and exits, so the weather engine stops trading.

## One thing to check on demo first

Kalshi's FIX dictionary names Side `1 = BUY_YES` and `2 = SELL_NO`. This client sends
the **YES price** for both sides, matching the REST API, so `ask 0.04` means "sell YES at
4¢" (the same as buying NO at 96¢). Confirm that with one safe order before trading:

```
(printf 'ORDER chk TICKER ask 0.9900 1 good_till_canceled post_only\n'; sleep 60) | ./kalshi-fix --gateway
```

Within the 60 seconds, look at your open orders on demo.kalshi.co. It should show as
selling YES at 99¢ (or buying NO at 1¢). Post-only means that if Kalshi read the price
the other way, the order is rejected instead of filling. It's cancelled automatically
when the gateway logs out.

## Tested

Against a strict mock acceptor: body lengths, checksums, sequence numbers and the Logon
signature all verified; TestRequest answered; 25 create/cancel pairs; IOC fills through
the gateway; the weather engine traded through it end to end. Not yet tested against
Kalshi itself.

Not implemented: the binary SBE encoding (a further step after this), order amends
(35=G), and retransmission sessions (KalshiRT).
