import http from 'k6/http';
import { check, sleep } from 'k6';
import { BASE_URL, API_KEY, dealerHttpParams } from './k6_dealer_config.js';
import { SharedArray } from 'k6/data';
import { Trend } from 'k6/metrics';

/**
 * Pre-deploy performance gate (QA-equivalent load shape)
 *
 * Matches the QA k6 report: 150 concurrent VUs per endpoint, one endpoint at a
 * time (sequential scenarios), default 30s per scenario, single dealer unless
 * DEALER_IDS lists more.
 *
 * Stress mode: set START_GAP_SEC smaller than SCENARIO_DURATION so scenarios overlap
 * (not QA parity).
 *
 * Usage (PowerShell example):
 *   $env:BASE_URL="http://127.0.0.1:8000"
 *   $env:API_KEY="acmeacmedealerapis"
 *   $env:DEALER_IDS="+91 90000 00000"
 *   $env:VUS="150"
 *   $env:SCENARIO_DURATION="30s"
 *   $env:GRACEFUL_STOP="0s"   # default; avoid 30s overlap between scenarios
 *   k6 run .\tests\k6_predeploy_gate.js
 */

/** Parse "30s" or "2m" → seconds (default 30). */
function scenarioDurationSec() {
  const raw = (__ENV.SCENARIO_DURATION || '30s').trim();
  const m = /^(\d+)(s|m)$/i.exec(raw);
  if (!m) return 30;
  const n = Number(m[1]);
  return m[2].toLowerCase() === 'm' ? n * 60 : n;
}

const VUS = Number(__ENV.VUS || 150);
const scenarioSec = scenarioDurationSec();
const DURATION = `${scenarioSec}s`;
// Sequential scenarios: next starts when previous slot ends (QA: 0s, 30s, 60s, …).
const START_GAP_SEC = Number(__ENV.START_GAP_SEC || scenarioSec);
const PAUSE_SEC = Number(__ENV.PAUSE_SEC || 1);
// k6 defaults gracefulStop to 30s: that overlaps the NEXT scenario's 150 VUs with the
// previous 150 still draining (300 total, not QA parity). Use 0s unless you need drain.
const GRACEFUL_STOP = (__ENV.GRACEFUL_STOP || '0s').trim();

function sec(v) {
  return `${v}s`;
}

// Keep the script honest: fail the run if we regress.
// Tune per endpoint later; this is a practical starting gate.
export const options = {
  discardResponseBodies: true,
  scenarios: (() => {
    const eps = [
      { name: 'health', start: 0, fn: 'health' },
      { name: 'overall_summary', start: 1, fn: 'overall_summary' },
      { name: 'top_products', start: 2, fn: 'top_products' },
      { name: 'category_breakdown', start: 3, fn: 'category_breakdown' },
      { name: 'channel_split', start: 4, fn: 'channel_split' },
      { name: 'subbrand_split', start: 5, fn: 'subbrand_split' },
      { name: 'analytics', start: 6, fn: 'analytics' },
      { name: 'product_search', start: 7, fn: 'product_search' },
    ];

    const out = {};
    for (const ep of eps) {
      out[ep.name] = {
        executor: 'constant-vus',
        vus: VUS,
        duration: DURATION,
        startTime: sec(ep.start * START_GAP_SEC),
        gracefulStop: GRACEFUL_STOP,
        exec: ep.fn,
        tags: { endpoint: ep.name },
      };
    }
    return out;
  })(),
  thresholds: {
    http_req_failed: ['rate<0.01'],
    checks: ['rate>0.95'],
    // Per-endpoint Trends (http_req_duration{name:...} stays empty in some k6 builds;
    // explicit Trends always record res.timings.duration).
    lat_health: ['p(95)<1000'],
    lat_overall_summary: ['p(95)<3000'],
    lat_top_products: ['p(95)<3000'],
    lat_category_breakdown: ['p(95)<3000'],
    lat_channel_split: ['p(95)<3000'],
    lat_subbrand_split: ['p(95)<3000'],
    lat_analytics: ['p(95)<3000'],
    lat_product_search: ['p(95)<3000'],
  },
  summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)', 'p(99)'],
};

const params = dealerHttpParams({
  headers: { 'x-api-key': API_KEY },
});

// Dealer IDs: comma-separated in env. If omitted, fall back to single.
const dealerIds = new SharedArray('dealer_ids', () => {
  const raw = (__ENV.DEALER_IDS || __ENV.DEALER_ID || '+91 90000 00000').trim();
  return raw
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
});

// One Trend per endpoint so thresholds always see real samples (ms).
const latHealth = new Trend('lat_health');
const latOverallSummary = new Trend('lat_overall_summary');
const latTopProducts = new Trend('lat_top_products');
const latCategoryBreakdown = new Trend('lat_category_breakdown');
const latChannelSplit = new Trend('lat_channel_split');
const latSubbrandSplit = new Trend('lat_subbrand_split');
const latAnalytics = new Trend('lat_analytics');
const latProductSearch = new Trend('lat_product_search');

const LAT_BY_LABEL = {
  health: latHealth,
  overall_summary: latOverallSummary,
  top_products: latTopProducts,
  category_breakdown: latCategoryBreakdown,
  channel_split: latChannelSplit,
  subbrand_split: latSubbrandSplit,
  analytics: latAnalytics,
  product_search: latProductSearch,
};

function pickDealerId() {
  // Spread VUs across dealers deterministically.
  const idx = (__VU - 1) % dealerIds.length;
  return dealerIds[idx];
}

function get(path, label) {
  const res = http.get(`${BASE_URL}${path}`, {
    ...params,
    tags: { endpoint: label },
  });
  LAT_BY_LABEL[label].add(res.timings.duration);
  check(res, {
    [`${label} status is 200`]: (r) => r.status === 200,
  });
  return res;
}

export function health() {
  get('/health', 'health');
  sleep(PAUSE_SEC);
}

export function overall_summary() {
  const dealerId = pickDealerId();
  get(`/dealers/${dealerId}/sales/overall-summary?distributionChannel=All`, 'overall_summary');
  sleep(PAUSE_SEC);
}

export function top_products() {
  const dealerId = pickDealerId();
  get(`/dealers/${dealerId}/sales/top-products?distributionChannel=All&limit=10`, 'top_products');
  sleep(PAUSE_SEC);
}

export function category_breakdown() {
  const dealerId = pickDealerId();
  get(`/dealers/${dealerId}/sales/category-breakdown?distributionChannel=All`, 'category_breakdown');
  sleep(PAUSE_SEC);
}

export function channel_split() {
  const dealerId = pickDealerId();
  get(`/dealers/${dealerId}/sales/channel-split?distributionChannel=All`, 'channel_split');
  sleep(PAUSE_SEC);
}

export function subbrand_split() {
  const dealerId = pickDealerId();
  get(`/dealers/${dealerId}/sales/subbrand-split?distributionChannel=All`, 'subbrand_split');
  sleep(PAUSE_SEC);
}

export function analytics() {
  const dealerId = pickDealerId();
  get(`/dealers/${dealerId}/sales/analytics?distributionChannel=All`, 'analytics');
  sleep(PAUSE_SEC);
}

export function product_search() {
  const dealerId = pickDealerId();
  // Vary page/sort to avoid measuring only a single cached response.
  const page = (__ITER % 5); // 0..4
  const sortBy = (__ITER % 2) === 0 ? 'value' : 'volume';
  const sortOrder = (__ITER % 3) === 0 ? 'asc' : 'desc';
  get(
    `/dealers/${dealerId}/sales/products/search?periodType=MTD&category=All&subBrand=All&distributionChannel=All&sortBy=${sortBy}&sortOrder=${sortOrder}&page=${page}&pageSize=25`,
    'product_search',
  );
  sleep(PAUSE_SEC);
}


