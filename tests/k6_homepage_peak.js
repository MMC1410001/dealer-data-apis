/**
 * Homepage peak load — 3 APIs only (matches mobile app):
 *   1. overall-summary   (sales summary)
 *   2. channel-split     (by channel)
 *   3. category-breakdown (by category)
 *
 * Simulates each user opening the dashboard: 3 parallel GETs per iteration.
 * Client caches once/day in prod; this script models the worst case (cold load).
 *
 * Usage (PowerShell):
 *   $env:BASE_URL="https://api.example.com"
 *   $env:API_KEY="acmeacmedealerapis"
 *   $env:VUS="10000"
 *   $env:DURATION="60s"
 *   $env:HTTP_TIMEOUT="120s"
 *   k6 run tests/k6_homepage_peak.js
 *
 * Optional:
 *   DEALER_IDS="+91 90000 00000,+91 90000 00000,..."  — comma-separated pool (else synthetic spread)
 *   RAMP_UP="5m"  — use ramping-arrival-rate executor instead of constant VUs
 */
import http from 'k6/http';
import { check, sleep } from 'k6';
import { Trend } from 'k6/metrics';
import { SharedArray } from 'k6/data';
import { BASE_URL, dealerHttpParams } from './k6_dealer_config.js';

const VUS = Number(__ENV.VUS || 10000);
const DURATION = (__ENV.DURATION || '60s').trim();
const PAUSE_SEC = Number(__ENV.PAUSE_SEC || 0);
const RAMP_UP = (__ENV.RAMP_UP || '').trim();

const params = dealerHttpParams();

const dealerPool = new SharedArray('dealer_pool', () => {
  const raw = (__ENV.DEALER_IDS || '').trim();
  if (raw) {
    return raw.split(',').map((s) => s.trim()).filter(Boolean);
  }
  // Spread VUs across a wide dealer id range (matches processed parquet population).
  const out = [];
  for (let i = 0; i < 5000; i++) {
    out.push(String(+91 90000 00000 + i));
  }
  return out;
});

const latSummary = new Trend('lat_overall_summary');
const latChannel = new Trend('lat_channel_split');
const latCategory = new Trend('lat_category_breakdown');
const latHomepageBatch = new Trend('lat_homepage_batch');

function pickDealerId() {
  const idx = (__VU + __ITER) % dealerPool.length;
  return dealerPool[idx];
}

function homepagePaths(dealerId) {
  const q = 'distributionChannel=All';
  return {
    summary: `/dealers/${dealerId}/sales/overall-summary?${q}`,
    channel: `/dealers/${dealerId}/sales/channel-split?${q}`,
    category: `/dealers/${dealerId}/sales/category-breakdown?${q}`,
  };
}

export const options = (() => {
  const thresholds = {
    http_req_failed: ['rate<0.02'],
    checks: ['rate>0.95'],
    lat_overall_summary: ['p(95)<5000'],
    lat_channel_split: ['p(95)<5000'],
    lat_category_breakdown: ['p(95)<5000'],
    lat_homepage_batch: ['p(95)<8000'],
  };

  if (RAMP_UP) {
    // Realistic morning rush: 10k users arrive over RAMP_UP, not all in one second.
    return {
      discardResponseBodies: true,
      scenarios: {
        homepage_ramp: {
          executor: 'ramping-vus',
          startVUs: 0,
          stages: [
            { duration: RAMP_UP, target: VUS },
            { duration: DURATION, target: VUS },
            { duration: '30s', target: 0 },
          ],
          gracefulRampDown: '30s',
          exec: 'homepageLoad',
        },
      },
      thresholds,
      summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)', 'p(99)'],
    };
  }

  return {
    discardResponseBodies: true,
    scenarios: {
      homepage_burst: {
        executor: 'constant-vus',
        vus: VUS,
        duration: DURATION,
        gracefulStop: '30s',
        exec: 'homepageLoad',
      },
    },
    thresholds,
    summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)', 'p(99)'],
  };
})();

export function homepageLoad() {
  const dealerId = pickDealerId();
  const paths = homepagePaths(dealerId);
  const t0 = Date.now();

  const responses = http.batch([
    ['GET', `${BASE_URL}${paths.summary}`, null, { ...params, tags: { endpoint: 'overall_summary' } }],
    ['GET', `${BASE_URL}${paths.channel}`, null, { ...params, tags: { endpoint: 'channel_split' } }],
    ['GET', `${BASE_URL}${paths.category}`, null, { ...params, tags: { endpoint: 'category_breakdown' } }],
  ]);

  latHomepageBatch.add(Date.now() - t0);
  latSummary.add(responses[0].timings.duration);
  latChannel.add(responses[1].timings.duration);
  latCategory.add(responses[2].timings.duration);

  check(responses[0], { 'overall_summary 200': (r) => r.status === 200 });
  check(responses[1], { 'channel_split 200': (r) => r.status === 200 });
  check(responses[2], { 'category_breakdown 200': (r) => r.status === 200 });

  if (PAUSE_SEC > 0) {
    sleep(PAUSE_SEC);
  }
}
