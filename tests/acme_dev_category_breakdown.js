import http from 'k6/http';
import { check, sleep } from 'k6';

// const BASE_URL = 'https://api.example.com';
const BASE_URL = 'https://api.example.com';
const API_KEY = 'acmeacmedealerapis';
const DEALER_ID = '+91 90000 00000';

const params = {
    headers: {
        'x-api-key': API_KEY,
        'Content-Type': 'application/json',
    },
};

export const options = {
    vus: 150,
    duration: '30s',
};

export default function () {
    let res = http.get(`${BASE_URL}/dealers/${DEALER_ID}/sales/category-breakdown`, params);
    check(res, { 'Category Breakdown status is 200': (r) => r.status === 200 });
    sleep(1);
}
