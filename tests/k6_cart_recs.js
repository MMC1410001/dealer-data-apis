// Load test for /cart-recs (one recommendations call per cart open; reference calls rarely).
//   $env:BASE_URL="http://127.0.0.1:8000"; $env:API_KEY="..."; k6 run tests/k6_cart_recs.js
// Env: VUS (default 50), DURATION (default 30s), DEALER_IDS (comma list), C12_DEALER_IDS (comma list)
import http from 'k6/http';
import { check, sleep } from 'k6';

const BASE = __ENV.BASE_URL || 'http://127.0.0.1:8000';
const H = { headers: { 'x-api-key': __ENV.API_KEY || '', 'Accept-Encoding': 'gzip' } };
const GEN = (__ENV.DEALER_IDS || '+91 90000 00000,+91 90000 00000,+91 90000 00000,+91 90000 00000,+91 90000 00000').split(',');
const C12 = (__ENV.C12_DEALER_IDS || '+91 90000 00000').split(',');

export const options = {
  vus: Number(__ENV.VUS || 50),
  duration: __ENV.DURATION || '30s',
  thresholds: {
    'http_req_failed{kind:recs}': ['rate<0.01'],
    'http_req_duration{kind:recs}': ['p(95)<1500'],
  },
};

export default function () {
  const r = Math.random();
  let res;
  if (r < 0.85) {
    const ch = ['10', '11', '21'][Math.floor(Math.random() * 3)];
    res = http.get(`${BASE}/cart-recs/dealers/${GEN[Math.floor(Math.random() * GEN.length)]}/recommendations?channel=${ch}`, Object.assign({ tags: { kind: 'recs' } }, H));
  } else if (r < 0.95) {
    res = http.get(`${BASE}/cart-recs/dealers/${C12[Math.floor(Math.random() * C12.length)]}/recommendations?channel=12`, Object.assign({ tags: { kind: 'recs' } }, H));
  } else {
    res = http.get(`${BASE}/cart-recs/meta`, Object.assign({ tags: { kind: 'meta' } }, H));
  }
  check(res, { '200': (x) => x.status === 200 });
  sleep(0.2);
}
