import http from 'k6/http';
import { check, sleep } from 'k6';

//Production
// const BASE_URL = 'https://api.example.com';
//Development
const BASE_URL = 'https://api.example.com';
const API_KEY = 'acmeacmedealerapis';

// You might need to change this to a valid dealer ID for testing
const DEALER_ID = '+91 90000 00000';

const params = {
    headers: {
        'x-api-key': API_KEY,
        'Content-Type': 'application/json',
    },
};

export const options = {
    scenarios: {
        health: {
            executor: 'constant-vus',
            vus: 150,
            duration: '30s',
            startTime: '0s',
            exec: 'testHealth',
        },
        overall_summary: {
            executor: 'constant-vus',
            vus: 150,
            duration: '30s',
            startTime: '30s',
            exec: 'testOverallSummary',
        },
        top_products: {
            executor: 'constant-vus',
            vus: 150,
            duration: '30s',
            startTime: '60s',
            exec: 'testTopProducts',
        },
        category_breakdown: {
            executor: 'constant-vus',
            vus: 150,
            duration: '30s',
            startTime: '90s',
            exec: 'testCategoryBreakdown',
        },
        channel_split: {
            executor: 'constant-vus',
            vus: 150,
            duration: '30s',
            startTime: '120s',
            exec: 'testChannelSplit',
        },
        subbrand_split: {
            executor: 'constant-vus',
            vus: 150,
            duration: '30s',
            startTime: '150s',
            exec: 'testSubbrandSplit',
        },
        sales_analytics: {
            executor: 'constant-vus',
            vus: 150,
            duration: '30s',
            startTime: '180s',
            exec: 'testSalesAnalytics',
        },
        product_search: {
            executor: 'constant-vus',
            vus: 150,
            duration: '30s',
            startTime: '210s',
            exec: 'testProductSearch',
        },
    },
    // thresholds: {
    //     http_req_failed: ['rate<0.01'],   // Error rate should be less than 1%
    //     http_req_duration: ['p(95)<2000'], // 95% of requests should complete within 2 seconds
    //     checks: ['rate>0.95'],            // At least 95% of checks (status 200) must pass
    // },
};

// 1. Health
export function testHealth() {
    let res = http.get(`${BASE_URL}/health`, params);
    check(res, { 'Health status is 200': (r) => r.status === 200 });
    sleep(1);
}

// 2. Overall Summary
export function testOverallSummary() {
    let res = http.get(`${BASE_URL}/dealers/${DEALER_ID}/sales/overall-summary`, params);
    check(res, { 'Overall Summary status is 200': (r) => r.status === 200 });
    sleep(1);
}

// 3. Top Products
export function testTopProducts() {
    let res = http.get(`${BASE_URL}/dealers/${DEALER_ID}/sales/top-products`, params);
    check(res, { 'Top Products status is 200': (r) => r.status === 200 });
    sleep(1);
}

// 4. Category Breakdown
export function testCategoryBreakdown() {
    let res = http.get(`${BASE_URL}/dealers/${DEALER_ID}/sales/category-breakdown`, params);
    check(res, { 'Category Breakdown status is 200': (r) => r.status === 200 });
    sleep(1);
}

// 5. Channel Split
export function testChannelSplit() {
    let res = http.get(`${BASE_URL}/dealers/${DEALER_ID}/sales/channel-split`, params);
    check(res, { 'Channel Split status is 200': (r) => r.status === 200 });
    sleep(1);
}

// 6. Subbrand Split
export function testSubbrandSplit() {
    let res = http.get(`${BASE_URL}/dealers/${DEALER_ID}/sales/subbrand-split`, params);
    check(res, { 'Subbrand Split status is 200': (r) => r.status === 200 });
    sleep(1);
}

// 7. Sales Analytics
export function testSalesAnalytics() {
    let res = http.get(`${BASE_URL}/dealers/${DEALER_ID}/sales/analytics`, params);
    check(res, { 'Sales Analytics status is 200': (r) => r.status === 200 });
    sleep(1);
}

// 8. Product Sales Search
export function testProductSearch() {
    let res = http.get(`${BASE_URL}/dealers/${DEALER_ID}/sales/products/search`, params);
    check(res, { 'Product Search status is 200': (r) => r.status === 200 });
    sleep(1);
}