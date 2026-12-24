# Cart recommendations API: integration guide

For the app team building the quick-order (cart) screen. The API serves precomputed lists. The app re-ranks them on the
device as the cart changes, so there are no API calls on add, remove or pack change.

- Base path: `/cart-recs`. All endpoints are `GET`. Send `x-api-key` (same key as the sales APIs) and `Accept-Encoding: gzip`.
- Data refreshes once a day, off-peak, on the previous day's sales. `GET /cart-recs/meta` gives the live `version`.
- Postman collection: `docs/cart_recs.postman_collection.json` (with example responses and tests).

## 1. Calls and when to make them

| When | Call | Size, gzip (dev, 18 Dec) | Keep in app until |
|---|---|---|---|
| App start / once a day | `GET /cart-recs/meta` | 0.2 KB | — compare `version` with the stored one |
| `version` changed | `GET /cart-recs/schemes` | 5.5 KB | next version |
| `version` changed | `GET /cart-recs/catalog?channel={ch}` | 31 KB (10/11/21), 121 KB (12) | next version |
| `version` changed | `GET /cart-recs/model` | 1.1 KB | next version |
| Cart screen opened | `GET /cart-recs/dealers/{dealer}/recommendations?channel={ch}` | 2.7 KB median (10/11/21), 0.5 KB (12) | end of session |
| "Why this?" tapped (optional) | same, plus `&explain=true` | ~3.6 KB | — |
| Shade / pack sheet (optional; the catalog already has it) | `GET /cart-recs/products/{product_code}/skus` | < 1 KB | — |
| Add, remove, change pack | **no call** | — | — |

## 2. Inputs

| Parameter | Where | Values | Notes |
|---|---|---|---|
| `dealer` | path | SAP dealer code, e.g. `+91 90000 00000` | Letters, digits, `-`, `_`, up to 20 characters; anything else returns 404 |
| `channel` | query | `10`, `11`, `21`, `12` (default `11`) | `10`, `11` and `21` return the same lists (group `gen`). `12` = institutional (group `c12`). Anything else returns 404 |
| `explain` | query | `true` / `false` (default) | Adds `why` (top ranking signals) to each item |
| `product_code` | path | e.g. `972002` | For `/products/{product_code}/skus` |

## 3. Outputs

### 3.1 `GET /cart-recs/dealers/{dealer}/recommendations?channel=11`

```jsonc
{
  "dealer_code": "+91 90000 00000",
  "channel_group": "gen",            // "gen" (10/11/21) or "c12" (12)
  "territory": "ANO",
  "sections": {
    "scheme":   [ /* ≤ 20, value + volume scheme products in one list; empty for channel 12 */ ],
    "frequent": [ /* ≤ 20, the dealer's top SKUs + SKUs due for repurchase */ ],
    "near_you": [ /* ≤ 10, popular in the territory (same channel group), not bought by the dealer in 90 days */ ]
  },
  "schemes": [ /* the dealer's progress on every scheme_id used above; empty for channel 12 */ ]
}
```

**Item fields** (one row per product; a product never repeats within a section, but can appear in two sections):

| Field | scheme | frequent | near_you | Meaning |
|---|:-:|:-:|:-:|---|
| `rank` | ✓ | ✓ | ✓ | Server order (1 = first) |
| `product_code` | ✓ | ✓ | ✓ | Base product |
| `sku` | ✓ | ✓ | ✓ | Default SKU for the card. In `frequent`, it is the exact SKU the dealer buys or that is due |
| `name` | ✓ | ✓ | ✓ | SKU name |
| `unit_price` | ✓ | ✓ | ✓ | ₹ per pack: the dealer's own median price, else the territory's, else national |
| `vol_per_unit` | ✓ | ✓ | ✓ | Litres / kg per pack (for volume schemes) |
| `days_90` | ✓ | ✓ | – | Days the dealer bought it in the last 90 days |
| `base_score` | ✓ | ✓ | – | `scheme`: model score without the offer term. `frequent`: final score (0–1) |
| `blend_model` | ✓ | – | – | `value` or `volume`: which model's offer term to add (see 4.3) |
| `scheme_ids` | ✓ | ✓ (gen) | `[]` | Up to 3 open schemes the product counts toward, best expected benefit first |
| `reason` | – | ✓ | – | `REPURCHASE_DUE` or `TOP` |
| `due`, `days_since`, `cycle_days` | – | ✓ | – | Due flag, days since the SKU was last bought, its usual gap in days |
| `variants` | ✓ | ✓ | ✓ | `{shade, mine: [[sku, days_bought, dealer_price], ≤4], terr: [sku, ≤6]}` within this channel group |
| `why` | `explain` | – | `explain` | `[[signal, contribution], …]`, top 3 |

Fields with no value are left out of the item, not sent as `null`.

**`schemes[]`** (progress, one per scheme_id):

| Field | Meaning |
|---|---|
| `scheme_id` | Join to `/schemes` for slabs, unit and label |
| `days_left` | Days left in the scheme window |
| `basis_now` | Achieved so far in the scheme's unit (₹ for `GSR`, litres for `L`, kg for `KG`, cartons for `CAR`) |
| `gsr_now` | ₹ billed so far on the scheme (for % schemes on volume) |
| `rs_per_unit` | ₹ per basis unit (1 for ₹ schemes) |
| `typical_month` | The dealer's usual monthly basis on this scheme (last 3 full months) |
| `eb_required_level` | Early Bird only: the lowest slab still allowed. The slabs in `/schemes` for this id already exclude lower bands |

Example (trimmed real response, dev, dealer +91 90000 00000, channel 11):

```json
{
  "dealer_code": "+91 90000 00000", "channel_group": "gen", "territory": "ANO",
  "sections": {
    "scheme": [
      {"rank": 1, "product_code": "933020", "sku": "9330208901320", "name": "PB 1 AB Style Power Bright-20L",
       "unit_price": 3320.24, "vol_per_unit": 20.0, "days_90": 3, "base_score": -0.7222, "scheme_ids": [9, 14],
       "blend_model": "volume",
       "variants": {"shade": "8901", "mine": [["9330208901320", 2, 3320.24], ["9330209901320", 1, 3274.18]],
                    "terr": ["9330209901320", "9330208901320", "9330209999097"]}}
    ],
    "frequent": [
      {"rank": 1, "product_code": "970020", "sku": "9700209922110", "name": "Style Stainer Fast Red-100ml",
       "unit_price": 66.93, "vol_per_unit": 0.1, "days_90": 1, "base_score": 1.0, "scheme_ids": [25, 24],
       "reason": "REPURCHASE_DUE", "due": true, "days_since": 56, "cycle_days": 9.0,
       "variants": {"shade": "9922", "mine": [["9700209922110", 1, 66.93]], "terr": ["9700209922110"]}},
      {"rank": 2, "product_code": "953004", "sku": "9530049922320", "name": "PT 22 Allwood PU Thinner-20L",
       "unit_price": 4555.98, "vol_per_unit": 20.0, "days_90": 4, "base_score": 0.7823, "scheme_ids": [2, 3],
       "reason": "TOP", "due": false, "days_since": 63, "cycle_days": 1.0,
       "variants": {"shade": "9922", "mine": [["9530049922320", 4, 4555.98]], "terr": ["9530049922320"]}}
    ],
    "near_you": [
      {"rank": 1, "product_code": "961001", "sku": "9610019921210", "name": "SGE BLACK Calista Sparkle Gloss-1L",
       "unit_price": 250.0, "vol_per_unit": 1.0, "scheme_ids": [],
       "variants": {"shade": "9921", "mine": [], "terr": ["9610019921210", "9610019920210", "9610019901210"]}}
    ]
  },
  "schemes": [
    {"scheme_id": 9,  "days_left": 14, "basis_now": 0.0,  "gsr_now": 0.0,     "rs_per_unit": 158.58, "typical_month": 393.58, "eb_required_level": null},
    {"scheme_id": 14, "days_left": 11, "basis_now": 0.0,  "gsr_now": 0.0,     "rs_per_unit": 165.37, "typical_month": 200.0,  "eb_required_level": null},
    {"scheme_id": 12, "days_left": 14, "basis_now": 16.0, "gsr_now": 8348.16, "rs_per_unit": 521.76, "typical_month": 30.0,   "eb_required_level": null}
  ]
}
```

Channel 12 for the same dealer returns `"channel_group": "c12"`, `"scheme": []`, `"schemes": []`, and its own `frequent` /
`near_you` (for example `AP CSS 1 L155 20L`, a tinted SKU the dealer buys under channel 12).

### 3.2 `GET /cart-recs/schemes`

```json
{"schemes": [
  {"scheme_id": 12, "component": "LUXURY", "label": "Luxury CN Slabs", "type": "VOLUME", "basis": "L",
   "cal_type": "A", "per_qty": null, "slabs": [[40, 2.5], [100, 3.0], [250, 3.5], [400, 4.0], [700, 4.25], [1200, 4.75]]},
  {"scheme_id": 14, "component": "PB PER 100", "label": "Additional Offer on Economy: Style Power Bright", "type": "VOLUME",
   "basis": "L", "cal_type": "C", "per_qty": 100, "slabs": [[100, 500]]},
  {"scheme_id": 24, "component": "STAINERS", "label": "Stainers", "type": "VOLUME", "basis": "L", "cal_type": "B",
   "per_qty": null, "slabs": [[5, 250], [10, 550], [20, 1350], [40, 3000], [80, 7200], [150, 0]]}
]}
```

- `type`: `VALUE` / `VOLUME`. `basis`: `GSR` (₹), `L`, `KG`, `CAR` (cartons).
- `slabs`: `[[start, amount], …]` in the basis unit. The amount depends on `cal_type`:
  - `A`: % of GSR;
  - `B`: fixed ₹;
  - `C`: ₹ per full block of `per_qty` units.
- `label`: the name to show on the tag.

### 3.3 `GET /cart-recs/catalog?channel=11`

```json
{"channel_group": "gen",
 "cols": ["sku", "product_code", "product_name", "shade_code", "shade_name", "pack", "price", "vol_per_unit", "dealers", "colour_code", "dealers_c12"],
 "rows": [["9410019901320", "941001", "PE One Pure Elegance", "9901", "PASTEL", "20 L", 9890.0, 20.0, 3014, null, 41]]}
```

- Only SKUs sold to that channel group's dealers in 90 days.
- `price` is the national median ₹ per pack.
- `colour_code` is set for tinted colours.

### 3.4 `GET /cart-recs/model`

`{reach_curve: {VALUE: [[x, p], …], VOLUME: […]}, blend: {value: {features, mean, sd, coef, intercept}, volume: {…}, "new near you": {…}}, feature_text: {signal: "plain words"}}`

The app uses only `reach_curve` and the `log_eb` entry of `blend.value` / `blend.volume` (4.3). `feature_text` turns `why`
signals into words.

### 3.5 `GET /cart-recs/meta`

`{"version": 2, "as_of": "20261218", "build_date": "2026-12-18", "loaded_at": "…", "rows": {…}}`

### 3.6 Errors

| Case | Status | Body |
|---|---|---|
| Unknown dealer, or no purchases in that channel group in 90 days | 404 | `{"detail": "no recommendations for dealer"}` |
| Unknown `channel` | 404 | `{"detail": "unknown distribution channel (use 10, 11, 12 or 21)"}` |
| Unknown product | 404 | `{"detail": "unknown product"}` |
| Missing / wrong `x-api-key` | 401 | `{"detail": "Unauthorized"}` |
| Store temporarily down | 503 | `{"detail": "cart recommendations temporarily unavailable"}`: hide the section and retry later |

The API never returns 500 from these endpoints.

## 4. Re-ranking on the device

### 4.1 State the app keeps

```text
REC      = recommendations response (this session)
SCHEMES  = /schemes by scheme_id;  CATALOG = /catalog rows by sku;  MODEL = /model
cart     = { sku: qty }                      // what is in the cart now
ordered  = { sku: qty }                      // placed today in this app (see 4.6), until the next daily refresh
shownSku = { product_code: sku }             // the pack / shade chosen on each card (default: item.sku)
prodSchemes = { product_code: Set(scheme_id) }   // union of scheme_ids over all sections
frozen   = section the dealer is tapping in (don't re-sort it under their finger)
```

### 4.2 Scheme arithmetic (same rule as the scheme team's engine, condonation included)

```js
const unitAdd = (basis, sku, price) => basis === 'GSR' ? price : basis === 'CAR' ? 1 : (CATALOG[sku]?.vol_per_unit || 0);
// price: dealer's own price from variants.mine if present, else item.unit_price for the default SKU, else CATALOG price
function priceOf(item, sku) {
  const m = (item.variants?.mine || []).find((x) => x[0] === sku);
  return m ? m[2] : sku === item.sku ? item.unit_price : (CATALOG[sku]?.price ?? item.unit_price);
}
// CN earned at a basis: clear cut + condonation (within 95% of the next slab -> 95% of the step; per block 95% of a block)
function cn(slabs, cal, pq, basis, gsr) {
  let rate = 0, next = null;
  for (const [s, a] of slabs) { if (basis + 1e-9 >= s) rate = a; else if (next === null) next = [s, a]; }
  const pay = (r) => cal === 'A' ? r / 100 * gsr : cal === 'B' ? r : 0;
  if (cal === 'C') {
    const per = pq || 1, blocks = Math.floor((basis + 1e-9) / per), frac = basis / per - blocks;
    return rate * blocks + (rate > 0 && basis > 0 && frac >= 0.95 - 1e-9 ? 0.95 * rate : 0);
  }
  let c = pay(rate);
  if (next && next[0] > 0 && Math.round(10000 * basis / next[0]) / 100 >= 95) c += 0.95 * Math.max(0, pay(next[1]) - pay(rate));
  return c;
}
// next target above the current basis: next slab start, or the next block for per-block (C) schemes
function nextThreshold(st, b) {
  const nxt = st.slabs.map(([s]) => s).find((s) => s > b + 1e-9);
  if (st.cal_type === 'C' && st.per_qty) { const blk = (Math.floor(b / st.per_qty + 1e-9) + 1) * st.per_qty; return nxt == null ? blk : Math.min(nxt, blk); }
  return nxt ?? null;
}
const interp = (c, x) => { if (x <= c[0][0]) return c[0][1];
  for (let i = 1; i < c.length; i++) if (x <= c[i][0]) { const [x0, y0] = c[i-1], [x1, y1] = c[i]; return y0 + (y1 - y0) * (x - x0) / (x1 - x0); }
  return c[c.length - 1][1]; };

// Run on every add / remove / pack change. Uses fields: schemes[].{scheme_id, basis_now, gsr_now, rs_per_unit,
// typical_month, days_left}; SCHEMES[id].{slabs, cal_type, per_qty, basis, type}; CATALOG[sku].{product_code, vol_per_unit}
function schemeState(items /* all items, all sections */) {
  const lines = { ...ordered }; for (const [s, q] of Object.entries(cart)) lines[s] = (lines[s] || 0) + q;
  const itemOf = (pc) => items.find((x) => x.product_code === pc);
  const S = {};
  for (const p of REC.schemes) {
    const st = SCHEMES[p.scheme_id]; let addB = 0, addG = 0, addB0 = 0, addG0 = 0;
    for (const [sku, q] of Object.entries(lines)) {
      const pc = CATALOG[sku]?.product_code; if (!q || !pc || !prodSchemes[pc]?.has(p.scheme_id)) continue;
      const price = priceOf(itemOf(pc) || { unit_price: CATALOG[sku].price }, sku);
      addG += q * price; addB += q * unitAdd(st.basis, sku, price);
      const q0 = ordered[sku] || 0; addG0 += q0 * price; addB0 += q0 * unitAdd(st.basis, sku, price);
    }
    const b0 = p.basis_now + addB0, g0 = p.gsr_now + addG0;      // before this cart (after today's orders)
    const b = p.basis_now + addB, g = p.gsr_now + addG;          // with this cart
    const thr = nextThreshold(st, b), rem = thr == null ? 0 : Math.max(0, thr - b);
    const now = cn(st.slabs, st.cal_type, st.per_qty, b, g);
    const gain = rem > 0 ? Math.max(0, cn(st.slabs, st.cal_type, st.per_qty, thr, g + rem * p.rs_per_unit) - now) : 0;
    const reach = rem > 0 ? interp(MODEL.reach_curve[st.type], Math.min(50, p.typical_month * p.days_left / 30 / rem)) : 1;
    S[p.scheme_id] = { st, b, rem, gain, ev: gain * reach,
                       earnedByCart: now - cn(st.slabs, st.cal_type, st.per_qty, b0, g0) };
  }
  return S;
}

// "ADD n → GET ₹X EXTRA CN" for the SKU on the card: fewest packs to the next slab (≤ 10), then the larger gain
function unlock(item, sku, S) {
  const price = priceOf(item, sku); let best = null;
  for (const id of item.scheme_ids) { const s = S[id]; if (!s || !s.rem || !s.gain) continue;
    const add = unitAdd(s.st.basis, sku, price); if (!add) continue;
    const n = Math.ceil(s.rem / add); if (n > 10) continue;
    if (!best || n < best.n || (n === best.n && s.gain > best.gain))
      best = { n, gain: s.gain, scheme: s.st, roi: s.gain / Math.max(1, n * price) }; }
  return best;
}
```

### 4.3 Section rules on add / remove / pack change

| | scheme | frequent | near_you |
|---|---|---|---|
| Order | Re-ranked on every change (below) | Server order (`rank`), fixed | Server order (`rank`), fixed |
| Card strip | `unlock()` → "ADD n → GET ₹X EXTRA CN*" | same | none |
| Tag | Scheme `label` of the unlock, else of the first `scheme_id` with `gain > 0` | same | none |
| "X more for the next level = n × pack" | From `rem` of that scheme and the shown SKU's pack | same | none |
| Extra line | — | If `reason = REPURCHASE_DUE`: "Time to reorder · you buy every {cycle_days} days, last {days_since} days ago" | — |
| Product added to cart | Stays in place with a qty stepper. The other sections re-rank | Stays in place with a stepper | Hidden from the list (unless this section is `frozen`) |
| Product removed from cart | Back to normal ranking | Unchanged | Shows again |

**Scheme section ranking:**

```js
function offerTerm(model, ev) {               // MODEL.blend[model]: features, mean, sd, coef
  const m = MODEL.blend?.[model]; const j = m ? m.features.indexOf('log_eb') : -1; if (j < 0) return 0;
  return m.coef[j] * (Math.log1p(Math.max(0, ev)) - m.mean[j]) / m.sd[j];
}
function rankScheme(items, S) {
  // 1) score = base_score + offer term (expected ₹ of the schemes the product counts toward, after the cart)
  const xs = items.map((it) => ({ it, sc: it.base_score + offerTerm(it.blend_model,
               it.scheme_ids.reduce((a, i) => a + (S[i]?.ev || 0), 0)) })).sort((a, b) => b.sc - a.sc).map((x) => x.it);
  // 2) products whose shown SKU unlocks a slab within 10 packs go first, best ROI (extra CN ÷ ₹ spent) first
  const ul = xs.map((it) => [it, unlock(it, shownSku[it.product_code] || it.sku, S)]).filter(([, u]) => u)
               .sort((a, b) => b[1].roi - a[1].roi).map(([it]) => it);
  return [...ul, ...xs.filter((it) => !ul.includes(it))];
}
```

A scheme that is reached (`rem = 0`) has `gain = ev = 0`. Its products drop down and lose the strip unless another
scheme still applies.

**Section header** (scheme and frequent):
- "Earn up to ₹{Σ gain}": the sum of `gain` over the unreached schemes used by the section.
- "✓ This order already earns you ₹{Σ earnedByCart}".
- When any scheme's `rem` turns 0 after an add, show a short toast: "You've unlocked a better rate on this order."

**Section order on screen:** by how much the dealer buys from each section (Σ `days_90`), so usually `frequent`, then `scheme`,
then `near_you`. Hide a section that has no items.

**Pack / shade change:** set `shownSku[product_code]`. `unlock()` and `unitAdd()` use that SKU's `vol_per_unit` and price,
so the strip's "n" changes with the pack.

**Channel 12:** no scheme section and no strips. Show only `frequent` and `near_you`, and offer only catalog SKUs with
`dealers_c12 > 0`.

### 4.4 Which fields each step uses

| Step | Fields |
|---|---|
| Scheme progress after cart | `schemes[].basis_now, gsr_now, rs_per_unit, typical_month, days_left` · `/schemes .slabs, cal_type, per_qty, basis, type` · catalog `product_code, vol_per_unit, price` · item `variants.mine[2]` (dealer price), `unit_price` |
| Scheme-section score | item `base_score, blend_model, scheme_ids` · `/model blend[m].features/mean/sd/coef` (log_eb) · `/model reach_curve` |
| Strip / tag / "X more" | item `scheme_ids` · shown SKU's `vol_per_unit`, price · `/schemes label` |
| Frequent extra line | item `reason, days_since, cycle_days` |
| Near-you hiding | item `product_code` vs cart |
| Card default SKU and chips | item `sku`, `variants.shade`, `variants.mine`, `variants.terr` · catalog by `product_code` and `shade_code` |

### 4.5 Cost

One change costs about 20 schemes × the cart lines, plus 50 items. That is well under 1 ms on a phone, and no network call.

### 4.6 After an order is placed

The lists refresh the next morning. Until then:
- Move the placed quantities from `cart` to `ordered`. `schemeState` adds `ordered` to `basis_now` / `gsr_now`, so progress and strips stay right for a second order the same day.
- **frequent:** for an ordered SKU, drop the reorder line and treat it as `TOP`.
- **near_you:** keep ordered products hidden.

## 5. How the lists are built (server side, for reference)

- **Channel groups:** `gen` uses channel 10, 11 and 21 sales; `c12` uses channel 12 only. Scheme progress counts channels 11 and 21 only (the scheme team's rule), so `c12` has no scheme section.
- **scheme:** products in the groups of the dealer's open schemes (bought by the dealer in 90 days, or by ≥ 2% of the territory).
  - Scored by a logistic blend of buying, territory and offer signals.
  - Value and volume candidates are scored by their own model and merged into one list (best score per product), top 20.
- **frequent:** per SKU over the sales history (from 1 Sep 2026):
  - **Cycle:** the median days between buying days.
  - **Due** (Chanakya's rule): cycle ≥ 7, ≥ 2 gaps, ≥ 3 buying days, span ≥ 30 days and days since ≥ 0.8 × cycle.
  - **Due score:** 0.5 + 0.5 × min(urgency ÷ 3, 1), where urgency = days since ÷ cycle.
  - **Top score:** 0.7 × buying days ÷ the dealer's max + 0.3 × value ÷ the dealer's max.
  - **Selection:** each product once, with its most-due SKU, otherwise its most-bought SKU. Top 20.
  - **Caveat:** a long-lapsed SKU (for example last bought 56 days ago on a 9-day cycle) still counts as due, as in Chanakya (reorder or win-back).
- **near_you:** products bought by ≥ 10% and at least 3 of the territory's dealers in the same channel group, not bought by this dealer in 90 days. Ranked by territory share, trend and co-buying. Top 10.
- **Defaults:** default SKU = the dealer's most-bought SKU of the product, else the territory's, else national. Prices follow the same order.
