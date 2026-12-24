/**
 * Shared k6 settings for dealer API scripts.
 *
 * Optional environment variables:
 *   BASE_URL       — API origin (no trailing slash). Default: dev HTTPS host below.
 *   API_KEY        — sent as x-api-key
 *   DEALER_ID      — dealer path segment
 *   HTTP_TIMEOUT   — per-request deadline (e.g. 120s, 300s). Default 120s — align with
 *                    ingress/proxy upstream timeouts so k6 fails on capacity, not a short client cap.
 *   TLS_INSECURE=1 — only for self-signed dev certs; never use against production.
 */
export const BASE_URL = (
    __ENV.BASE_URL || 'https://api.example.com'
).replace(/\/$/, '');

export const API_KEY = __ENV.API_KEY || 'acmeacmedealerapis';
export const DEALER_ID = __ENV.DEALER_ID || '+91 90000 00000';

export function dealerHttpParams(overrides = {}) {
    const { headers: extraHeaders, ...rest } = overrides;
    const params = {
        headers: {
            'x-api-key': API_KEY,
            'Content-Type': 'application/json',
            ...(extraHeaders || {}),
        },
        timeout: __ENV.HTTP_TIMEOUT || '120s',
        ...rest,
    };
    if (__ENV.TLS_INSECURE === '1') {
        params.insecureSkipTLSVerify = true;
    }
    return params;
}
