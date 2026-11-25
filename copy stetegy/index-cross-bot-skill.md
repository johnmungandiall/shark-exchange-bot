# Skill — Index Cross: ఏ segment కి అయినా trading bot కట్టడం

**ఏం చేస్తుంది:** ఈ engine లో ఉన్న **Index Cross** strategy ని ఒక self-contained
playbook గా చూపిస్తుంది. దీన్ని follow చేసి NIFTY options, stock options, futures,
equity intraday, commodity, crypto — **ఏ segment కి అయినా** bot కట్టవచ్చు.

**ఎలా వాడాలి:** కింది 9 steps order లో చేయి. Step 1–7 అన్ని segment కి ఒకటే
(engine మారదు). Step 8 మాత్రమే segment-specific adapter.

Project: `Qwantonomous-Engine` (Dart package `strategy_server`). Source of truth:
`lib/services/index_cross_engine.dart#IndexCrossEngine`.

---

## 1. Strategy — ఒక్క వాక్యం

ఒక price series (index spot లేదా ఒక contract premium) చుట్టూ **auto Base Line**
form అవుతుంది. Price ఆ line కి `± Offset %` దాటితే **CALL/BUY**, వెనక్కి Base
Line కి వచ్చింది క్షణం **EXIT**. Base Line position ఉన్నప్పుడు profit వైపు
trail అవుతుంది — అంటే exit line కూడా కలిసి కదులుతుంది.

```
Above line = base × (1 + offset%)   ──మీదికి దాటితే──►  ENTER (CALL / LONG)
─────────  Base Line (auto, trails)  ──ఇక్కడికి తిరిగొస్తే──►  EXIT
Below line = base × (1 − offset%)   ──కిందికి దాటితే──►  ENTER (PUT / SHORT)
```

Base Line **user type చేయదు** — market నుంచి automatic గా form అవుతుంది.

---

## 2. Engine యొక్క పూర్తి rule set (verified from code)

### 2.1 Base Line ఎప్పుడు form అవుతుంది
- `seedTicks` **distinct** prices వరకు ఏమీ చేయదు. App లో default `1` —
  మొదటి tick కే line form.
- **Repeated price = stale replay**, లెక్కలోకి రాదు (broker subscribe-confirm
  పాత LTP ని మళ్ళీ పంపుతుంది — అది line ని తప్పు స్థాయిలో fix చేయకూడదు).
- Option: **time anchor** — clock `HH:MM:SS` దాటిన తర్వాత మొదటి tick కి line
  form అవుతుంది (tick count bypass అవుతుంది).
- `warmupSamples: 0` — app లో settle window లేదు; line form అయిన వెంటనే
  మొదటి breakout enter అవ్వవచ్చు.

### 2.2 Entry
| పరిస్థితి | Action |
|---|---|
| `price >= base × (1 + offset%)` | CALL entry |
| `price <= base × (1 − offset%)` | PUT entry |
| Side mode = `UP` | PUT breakouts ignore |
| Side mode = `DOWN` | CALL breakouts ignore |
| premium source ON | PUT side ఎప్పుడూ enter అవ్వదు (contract ఒకటే) |

**Entry delay** (`entryDelayEnabled` / `entryDelayMs`): line దాటినా వెంటనే కాదు
— ఆ window మొత్తం line ఆవల **hold** అయితేనే entry. లోపలికి జారితే arm **cancel**.

**Pullback entry zone** (`entryZonePct`): entry band లో ఉంటే వెంటనే entry.
Price band దాటి దూరం పోయిందా → **తిరిగి band లోకి వచ్చే వరకు wait**.
Zone return timeout (`entryZoneTimeoutSeconds`) దాటితే: arm **stop** (ఆ breakout
trade అవ్వదు) + Base Line **అప్పటి ప్రైస్ కే** వెంటనే re-form (పాత line కోసం
wait చేయదు).

### 2.3 Exit — ఎప్పుడూ Base Line
| Side | Exit condition |
|---|---|
| CALL | `price <= baseline` |
| PUT | `price >= baseline` |

**Exit delay** (`exitDelayMs`): line ని touch చేసినా window మొత్తం hold అయితేనే
exit; లోపలికి తిరిగి వెళ్ళితే pending exit cancel.

**Exit ఎప్పుడూ fire అవుతుంది** — trade window gate, side mode, ఏదీ exit ని
ఆపదు. Entry మాత్రమే gate కి లోబడుతుంది.

### 2.4 Trailing — ఇదే strategy యొక్క గుండె
- Trailing distance = **Offset % + Trail %** (రెండూ కలుపుతారు, ఒకటి కాదు).
  - CALL: `baseline = highest × (1 − (offset+trail)/100)` — పైకి మాత్రమే
  - PUT: `baseline = lowest × (1 + (offset+trail)/100)` — కిందికి మాత్రమే
- ఎందుకు కలపాలి: Trail % ఒక్కటే వాడితే entry క్షణంలోనే line price మీద
  కూర్చుంది → ఒక tick తో square-off (`Offset 0.01` / `Trail 0.001` bug).
  కలిపితే ratchet target entry లో breakout line కి **కింద** ఉంటుంది, so line
  కదలదు; price `Offset+Trail` దాటిన తర్వాతే trail మొదలవుతుంది.
- `trailPct = 0` → line freeze (పాత behaviour).

**Flat bottom trail** (`bottomTrailPct`): position లేనప్పుడు line lowest price ని
follow చేస్తుంది — `lowest × (1 + pct%)`. `0` = freeze.

**Trail open only** (`trailOpenOnlyEnabled`): flat లో ఈ follow-down ఆగిపోతుంది;
position ఉన్నప్పుడు మాత్రమే trail.

**Suppression rule (తప్పక port చేయాలి):** engine యొక్క `side` exit *decision*
tick లోనే `none` అవుతుంది, కానీ square-off async (cancel → settle → retries).
ఆ window లో engine flat అనుకుంటుంది, broker లో leg ఇంకా live. అప్పుడు
`flatTrailSuppressed = true` push చేయాలి — లేకపోతే line live position కిందికి
జారి exit ని దూరం లాగేస్తుంది. Suppress ఉన్నప్పుడు watermark కూడా bank అవ్వదు
(తర్వాత snap down అవ్వకూడదు).

### 2.5 Flip mode (optional)
`flipOnOppositeEnabled` ON: Base Line hit అయిన tick లోనే ఇంకో side open
(CALL → PUT). **Exit అప్పుడూ Base Line నే.** Offset band మాత్రం entry దగ్గర
re-form అవుతుంది (`entry × (1 ± offset%)`).
Premium source లో flip inert (ఇంకో leg లేదు) — side flat అవుతుంది, phantom
position trail చేయదు.

---

## 3. Guard layer — bot కి తప్పనిసరి (Index Cross లో ఇవి implement అయ్యాయి)

బాట్ ని కట్టేటప్పుడు **strategy** వేరు, **safety** వేరు. ఈ 5 guard లు strategy
పైన పని చేస్తాయి; ఏదీ entry/exit rule ని మార్చవు.

| Guard | Rule | Refusal (ఎప్పుడూ fire అవ్వకూడదు) |
|---|---|---|
| **Premium stop** | open leg premium `entry × (1 − pct%)` కి touch అయితే close | `pct<=0`, unreadable entry/LTP |
| **IV gate** | live IV `>= limit%` అయితే **కొత్త entry ఆగుతుంది** (IV WARMUP — line కూడా form అవ్వదు) | IV unreadable ⇒ block చేయదు |
| **Price-freeze watchdog** | `N` seconds price variation లేకపోతే square-off | — |
| **Feed-outage reconcile** | feed dead లో order close అయితే, తిరిగి వచ్చాక broker position book చదివి engine reset | book unreadable ⇒ reset చేయదు |
| **Target ladder** | లక్ష్యం తగిలాక ఆగకుండా `next = PnL + step` కి restart | `step<=0`; square-off confirm అవ్వకపోతే continue చేయదు |

**IV gate: open position ని ఎప్పుడూ touch చేయదు.** Exit + trailing యథాతథం.
**Premium stop:** premium వైపు నుంచి close చేసినప్పుడు decision engine ని
`reset()` చేయాలి + last-fed dedup clear చేయాలి — లేకపోతే engine `call`/`put` లో
ఇరుక్కుపోయి మళ్ళీ ఎప్పుడూ enter అవ్వదు, పాత line ని trail చేస్తూనే ఉంటుంది.

**Feed outage numbers (verified):** gap `3 s` = outage; give-up `15 s`;
close-settle `3 s` (positive quantity ఇంకా "close in flight" గా పరిగణించాలి).
`null` quantity = unknown ≠ flat.

**Target ladder:** rung = money in hand + step (Global Target ని చదవదు).
`maxGap` ON ⇒ rung `pnl + maxGap` కి కిందకి లాగుతుంది (పైకి ఎప్పుడూ కదలదు).
Rung restart: engine reset **ముందు** seed-tick count push చేయాలి, restart
తర్వాత **మళ్ళీ** reset (stop window లో వచ్చిన ticks throw away).

---

## 4. Parameters — shipped defaults

| Key | Default | Meaning |
|---|---|---|
| `INDEX_CROSS_OFFSET_PCT` | `0.005` | breakout half-width % |
| `INDEX_CROSS_TRAIL_PCT` | `0.5` | Up Trail % (position ఉన్నప్పుడు) |
| `INDEX_CROSS_BOTTOM_TRAIL_PCT` | `0.5` | Down Trail % (flat లో) |
| `INDEX_CROSS_BOTTOM_OFFSET_PCT` | `0.5` | lower line **display only** — decision లో పాల్గొనదు |
| `INDEX_CROSS_SEED_TICKS` | `1` | line form అవ్వడానికి distinct ticks |
| `INDEX_CROSS_ENTRY_ZONE_PCT` | `0.001` | pullback band width % (`0` = off) |
| `INDEX_CROSS_ENTRY_ZONE_TIMEOUT_SECONDS` | `0` | band return wait (`0` = unlimited) |
| `INDEX_CROSS_FLIP_ON_OPPOSITE_ENABLED` | `false` | flip mode |
| `INDEX_CROSS_SIDE_MODE` | `both` | `both` / `UP` / `DOWN` |
| `INDEX_CROSS_PRICE_SOURCE` | `index` | `index` / `premium` |
| `INDEX_CROSS_PREMIUM_STOP_ENABLED` / `_PCT` | `false` / `10` | premium-side exit |
| `INDEX_CROSS_IV_LIMIT_ENABLED` / `_PCT` | `false` / `0` | IV ceiling (`0` = not configured) |
| `INDEX_CROSS_TARGET_LADDER_ENABLED` / `_STEP` | `false` / empty | ladder ON + ₹ step |
| `INDEX_CROSS_TARGET_LADDER_SEED_TICKS` | `3` | rung తర్వాత కొత్త line ticks |
| `INDEX_CROSS_TARGET_LADDER_MAX_GAP_ENABLED` / `_MAX_GAP` | `false` / empty | gap ceiling |
| `STRATEGY_DELAY_ICX_ENTRY_ENABLED` / `_MS` | `true` / `1000` | entry confirmation |
| `STRATEGY_DELAY_ICX_EXIT_ENABLED` / `_MS` | `true` / `500` | exit confirmation |

Getters: `lib/config/server_config.dart#strategyIndexCrossOffsetPct` (అదే pattern
మిగతా వాటికి). Ranges: `trail/bottomTrail >= 0`, `offset > 0`, `seedTicks >= 1`,
`ladder step > 0 else no-op`.

---

## 5. Portable state machine (ఏ language కి అయినా)

```
state: {baseline, side ∈ {none,call,put}, highest, lowest, lowestFlat,
        pendingEnter, pendingExit, zoneBreachAt, entryBlocked, flatSuppressed}

onTick(price, now):
  if price <= 0: return NONE

  # --- Base Line form ---
  if baseline == null:
      if timeAnchorEnabled and now < anchorTime: remember price; return NONE
      if price == lastPrice: return NONE          # stale replay
      distinct += 1
      if distinct < seedTicks: remember price; return NONE
      baseline = price; distinct = 0; return NONE

  above = baseline * (1 + offset/100)
  below = baseline * (1 - offset/100)

  if entryBlocked and side == none:               # IV WARMUP
      baseline = null; lowestFlat = null; lastPrice = null; return NONE

  decide per side:
    none:
      pendingEnter ఉంటే:
        invalid := (call and price < above) or (put and price > below)
        if invalid and side not allowed: cancel; 
        elif outside zone: waitTimeout(...)       # past timeout ⇒ stop arm,
                                                  #   baseline = price, lowFlat = price
        elif now - armedAt >= entryDelay: open(side); return ENTER
      else if warmedUp and price >= above and allows(call):
        if entryDelay == 0 and insideZone(call): open(call); return ENTER
        else armEnter(call)
      else if price <= below:  ... mirror ...
    call:
      highest = max(highest, price)
      if flipActive: return flipFromCall(price, baseline, now)
      if price <= baseline:
        if exitDelay == 0: side = none; return EXIT
        else arm/confirm exit window; if price > baseline: cancel pending
    put: mirror, using lowest and price >= baseline

  # --- trailing (అన్ని branches తర్వాత) ---
  if side == call and trailPct > 0: baseline = max(baseline, highest*(1-(offset+trail)/100))
  if side == put  and trailPct > 0: baseline = min(baseline, lowest *(1+(offset+trail)/100))
  if side == none:
      if flatSuppressed: lowestFlat = null
      else:
          lowestFlat = min(lowestFlat, price)
          if bottomTrailPct > 0: baseline = min(baseline, lowestFlat*(1+bottomTrailPct/100))
  lastPrice = price; return decision
```

Reference implementation (port చేసేటప్పుడు పక్కన పెట్టుకో):
`lib/services/index_cross_engine.dart#IndexCrossEngine.onTick`.

---

## 6. Bot build recipe — 7 steps, ఏ segment కి అయినా

### Step 1 — ఒక single price series ఎంచుకో
Engine కి **ఒకటే** price stream కావాలి. అది ఏదైనా కావచ్చు: index spot,
future price, stock LTP, contract premium, crypto ticker.
- Series **continuously available** గా ఉండాలి (websocket / tick feed).
- Series scale మారకూడదు — CE premium నుంచి PE premium కి మారితే line అర్థం
  పోతుంది (అందుకే దీనికి ప్రత్యేక socket).
- Repeated LTP ని line anchor కోసం వాడకూడదు (seed guard).

### Step 2 — Engine ని pure గా పెట్టుకో
Engine లో socket, order, UI, timer ఉండకూడదు — `onTick(price) → decision` మాత్రమే.
అప్పుడే దాన్ని unit test చేయగలవు (broker / market లేకుండా). ఈ repo లో అదే
pattern: engine pure, controller wiring.

### Step 3 — Decision → instrument mapping
Engine CALL/PUT అని చెబుతుంది; **ఏ instrument కొనాలి** అనేది adapter నిర్ణయం:

| Segment | CALL side | PUT side | Strike/contract |
|---|---|---|---|
| Index options | CE | PE | `{UNDERLYING}{DDMMMYY}{STRIKE}{CE\|PE}` |
| Stock options | CE | PE | అదే format, stock underlying |
| Futures | long future | short future | current month contract |
| Equity intraday | buy equity | sell/short (కుదిరితే) | cash symbol |
| Commodity / crypto | long | short | exchange symbol |

Strike step: NIFTY `50`, SENSEX `100`, BANKNIFTY `100` —
`lib/ui/server_controller.dart#strikeStepForIndex`. ATM = `round(spot/step)*step`.
సరైన strike = `contracts/…` picker (`OptionSymbolsFetchService#buildStrikeLadder`).

**Buy and watch ఒకటే instrument అయి ఉండాలి.** Index spot చూసి option కొనడం =
index ఎగిరినా premium ఎగకపోవచ్చు (delta/theta/IV). దీని fix: `INDEX_CROSS_PRICE_SOURCE
= premium` — అప్పుడు చూసే premium, కొనే contract ఒకటే.

### Step 4 — Order router
Entry: side set → old leg square-off → నయా order. ఒక్కొక్క entry/exit కి
**single-flight lock** (`busy` flag) — tick rate లో రెండో run overlap అవ్వకూడదు.
Exit: position close (cancel pending orders optional, settle 200 ms, retries).
Order placement ని engine నుంచి వేరుగా ఉంచు (`BrokerGateway` pattern —
`lib/domain/gateways/broker_gateway.dart#BrokerGateway`: 3 methods మాత్రమే).

### Step 5 — Gates & guards
- **Trading window gate**: entry మాత్రమే, exit కాదు
  (`ServerController#crossEntryAllowedNow`).
- Premium stop, IV gate, price-freeze, target ladder — Section 3.
- Har guard **unreadable input ⇒ fire అవ్వకూడదు** (dead feed = trade ని close
  చేయకూడదు).

### Step 6 — Recovery (ఇది లేకపోతే bot "dead" గా కనిపిస్తుంది)
- Feed gap `>= 3 s` ⇒ outage arm.
- తిరిగి వచ్చాక **broker position book** చదువు (`null` = unknown, `0` = flat).
- believed-open + flat ⇒ engine `reset()` + pending force-entry clear + last-fed
  dedup clear ⇒ కొత్త line form అవుతుంది, trading మళ్ళీ మొదలవుతుంది.
- `15 s` లో book రాకపోతే ఏమీ మార్చకు (stale line, తర్వాతి Exit/Start repair).

### Step 7 — Tests (market లేకుండా)
1. Line form: `seedTicks` distinct ticks, repeated price లెక్కించబడదు.
2. Breakout → entry; entry delay లో జారితే cancel.
3. Base Line return → exit; exit delay hold.
4. Trailing = `offset + trail`; entry క్షణంలో line కదలకూడదు.
5. Flat bottom trail పైకి ఎప్పుడూ కదలకూడదు.
6. Zone: band లో ఉంటే enter, దాటితే wait, timeout తర్వాత re-form.
7. Guards: `0`/junk/NaN ⇒ no-op (fire అవ్వకూడదు); IV gate open position ని
   touch చేయకూడదు.
8. Flip: exit close, opposite open; premium source లో flip inert.
9. Feed outage: `null` ⇒ reset చేయదు; positive ⇒ Base Line ఉంచుతుంది.

Reference tests: `test/index_cross_engine_test.dart`,
`test/index_cross_entry_zone_test.dart`, `test/index_cross_iv_gate_test.dart`,
`test/premium_stop_test.dart`, `test/feed_outage_reconcile_test.dart`,
`test/index_cross_target_ladder_test.dart`.

---

## 7. Segment adapters — ఏం మారుతుంది, ఏం మారదు

**మారదు:** entry/exit/trailing/zone/delays/guards — ఇవి price series మీద మాత్రమే
ఆధారపడతాయి.

**మారుతుంది:**

| అంశం | Index options | Futures | Equity intraday | Crypto |
|---|---|---|---|---|
| Lot/qty | lot size × lots | lots | shares | exchange min size |
| Tick size | `round` to strike | tick rounding | ₹0.05 tick | exchange tick |
| Session | 09:15–15:30 IST | 09:15–15:30 | 09:15–15:30 | 24×7 |
| Expiry rollover | monthly/weekly symbol మారుతుంది | month roll | none | none |
| Overnight risk | square-off mandatory | square-off | square-off | optional |
| Short allowed | PUT కొనడం ద్వారా | అవును | కుదరదు (CALL side మాత్రమే) |

**Expiry rollover trap:** `EXPIRY` మారిన రోజు symbol మారుతుంది ⇒ engine reset
చేయాలి (కొత్త price scale). ఈ repo లో AUTO symbol source కూడా **order close
అయిన తర్వాతే** కొత్త strike apply చేస్తుంది — live trade కింద line reset
అవ్వకూడదు.

---

## 8. Traps (ఇవి మళ్ళీ మళ్ళీ వస్తాయి)

1. **Trail % ఒక్కటే వాడటం** → entry లోనే line price మీద, ఒక tick square-off.
   ఎప్పుడూ `offset + trail`.
2. **Engine `side` = flat అని broker book = flat అని ఒకటే అనుకోవడం.** Square-off
   async; `flatTrailSuppressed` push చేయకపోతే line live position కిందికి జారుతుంది.
3. **Guard close తర్వాత engine reset మర్చిపోవడం** → ఆ session ఇక ఎప్పుడూ enter
   అవ్వదు (dead side), పాత line trail చేస్తూనే ఉంటుంది.
4. **`null` ని `0` గా చదవడం.** Unreadable quantity/IV/price = unknown ⇒ ఏ
   decision తీసుకోకూడదు.
5. **Lower line (bottom offset) ని exit గా వాడటం.** అది **display only**.
6. **Entry delay/timeout లో clock start point తప్పు.** Zone timeout clock
   **entry delay తర్వాతే** మొదలవ్వాలి, break నుంచి కాదు.
7. **Repeated LTP ని line anchor గా వాడటం.** Stale replay ⇒ తప్పు line.
8. **Exit ని window gate తో ఆపడం.** Entry మాత్రమే gate; exit ఎప్పుడూ fire.
9. **Zone timeout తర్వాత పాత line కోసం wait చేయడం.** వెంటనే current price కే
   re-form + `lowestFlat` కూడా reseed (లేకపోతే trail line ని వెనక్కి లాగుతుంది).
10. **Symbol scale మారినా engine reset చేయకపోవడం** (CE→PE, expiry roll).

---

## 9. Project లో ఎక్కడ ఉంది (reference map)

| భాగం | File / symbol |
|---|---|
| Pure engine | `lib/services/index_cross_engine.dart#IndexCrossEngine` |
| Decision enum | `IndexCrossDecision` / `IndexSide` / `IndexCrossSideMode` |
| Feed + decision routing | `lib/ui/server_controller.dart#_feedIndexCrossEngine`, `#_handleIndexCrossDecision`, `#_indexCrossEnterSide` |
| Trade window gate | `lib/services/auto_stop_scheduler.dart#crossGateDecision`, `kCrossWindowStart` |
| Premium-side exit | `lib/services/premium_stop.dart#PremiumStop` |
| IV gate | `lib/services/index_cross_iv_gate.dart#IndexCrossIvGate` |
| Target ladder | `lib/services/index_cross_target_ladder.dart#IndexCrossTargetLadder` |
| Feed outage | `lib/services/feed_outage_reconcile.dart#FeedOutageReconcile` |
| Strike step / ATM | `lib/ui/server_controller.dart#strikeStepForIndex`, `lib/services/option_symbols_fetch_service.dart#atmStrikeFor` / `#buildStrikeLadder` |
| Settings keys | `lib/config/env_loader.dart#_defaults`, `lib/config/server_config.dart#strategyIndexCross*` |
| UI dialog / pill | `lib/ui/dashboard_dialogs.dart#_IndexCrossSettingsDialog`, `lib/ui/dashboard_screen.dart#_buildIndexCrossPillTuning` |
| Flow doc | `docs/index-cross-flow.md`, `kb/features/index-cross.md` |

---

## 10. ఒక్క పేజీ checklist (bot కట్టే ముందు)

- [ ] Price series ఒకటే, scale మారదు, tick feed live
- [ ] Engine pure (`onTick` → decision), tests వేరుగా
- [ ] Decision → instrument mapping clear (CALL=?, PUT=?)
- [ ] Entry/exit single-flight lock
- [ ] `offset + trail` trailing; flat bottom trail separate
- [ ] `flatTrailSuppressed` push (open leg / in-flight exit)
- [ ] Delays (entry/exit) + pullback zone + zone timeout
- [ ] Premium stop (optional), IV gate (optional) — open position ని touch చేయవు
- [ ] Price-freeze watchdog + feed-outage reconcile
- [ ] Target ladder (optional) — next = PnL + step, square-off confirm తర్వాతే restart
- [ ] Trading window gate entry కే, exit కి కాదు
- [ ] Session square-off / expiry rollover reset
- [ ] 9 test groups pass
