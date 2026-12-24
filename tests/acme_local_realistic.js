import http from 'k6/http';
import { check, sleep } from 'k6';
import { BASE_URL, DEALER_ID, dealerHttpParams } from './k6_dealer_config.js';

const DURATION = __ENV.SCENARIO_DURATION || '120s';
const VUS = Number(__ENV.VUS || 150);
const START_GAP_SEC = Number(__ENV.START_GAP_SEC || 125);
const PAUSE_SEC = Number(__ENV.PAUSE_SEC || 1);

const params = dealerHttpParams();

function sec(v) {
  return `${v}s`;
}

const endpoints = [
  { name: 'health', path: '/health' },
  { name: 'overall_summary', path: `/dealers/${DEALER_ID}/sales/overall-summary` },
  { name: 'top_products', path: `/dealers/${DEALER_ID}/sales/top-products` },
  { name: 'category_breakdown', path: `/dealers/${DEALER_ID}/sales/category-breakdown` },
  { name: 'channel_split', path: `/dealers/${DEALER_ID}/sales/channel-split` },
  { name: 'subbrand_split', path: `/dealers/${DEALER_ID}/sales/subbrand-split` },
  { name: 'analytics', path: `/dealers/${DEALER_ID}/sales/analytics` },
  { name: 'product_search', path: `/dealers/${DEALER_ID}/sales/products/search` },
];

const scenarios = {};
for (let i = 0; i < endpoints.length; i++) {
  const ep = endpoints[i];
  scenarios[ep.name] = {
    executor: 'constant-vus',
    vus: VUS,
    duration: DURATION,
    startTime: sec(i * START_GAP_SEC),
    exec: ep.name,
    tags: { endpoint: ep.name },
  };
}

export const options = {
  discardResponseBodies: true,
  scenarios,
  thresholds: {
    http_req_failed: ['rate<0.01'],
    http_req_duration: ['p(95)<3000'],
    checks: ['rate>0.95'],
    'http_req_duration{endpoint:health}': ['p(95)<1000'],
    'http_req_duration{endpoint:overall_summary}': ['p(95)<3000'],
    'http_req_duration{endpoint:top_products}': ['p(95)<3000'],
    'http_req_duration{endpoint:category_breakdown}': ['p(95)<3000'],
    'http_req_duration{endpoint:channel_split}': ['p(95)<3000'],
    'http_req_duration{endpoint:subbrand_split}': ['p(95)<3000'],
    'http_req_duration{endpoint:analytics}': ['p(95)<3000'],
    'http_req_duration{endpoint:product_search}': ['p(95)<3000'],
  },
  summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)', 'p(99)'],
};

function hit(path, label) {
  const res = http.get(`${BASE_URL}${path}`, {
    ...params,
    tags: { endpoint: label },
  });
  check(res, {
    [`${label} status is 200`]: (r) => r.status === 200,
  });
  sleep(PAUSE_SEC);
}

export function health() {
  hit('/health', 'health');
}

export function overall_summary() {
  hit(`/dealers/${DEALER_ID}/sales/overall-summary`, 'overall_summary');
}

export function top_products() {
  hit(`/dealers/${DEALER_ID}/sales/top-products`, 'top_products');
}

export function category_breakdown() {
  hit(`/dealers/${DEALER_ID}/sales/category-breakdown`, 'category_breakdown');
}

export function channel_split() {
  hit(`/dealers/${DEALER_ID}/sales/channel-split`, 'channel_split');
}

export function subbrand_split() {
  hit(`/dealers/${DEALER_ID}/sales/subbrand-split`, 'subbrand_split');
}

export function analytics() {
  hit(`/dealers/${DEALER_ID}/sales/analytics`, 'analytics');
}

export function product_search() {
  hit(`/dealers/${DEALER_ID}/sales/products/search`, 'product_search');
}
