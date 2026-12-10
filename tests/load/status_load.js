// S2 상태 조회 부하 (k6). 진행기 tests/load/s2run.py 가 k6 VM 에서 실행한다. 직접 실행할 때도 환경 변수는 같다:
//   SSL_CERT_FILE=~/lk/ca.crt BASE=https://<lb> IDS_FILE=ids.txt RATES=100,300,600,1000 STEP_SEC=60 HOLD_SEC=120 \
//   SUMMARY=summary.json k6 run --quiet status_load.js
//
// - 인증서 검증을 끄지 않는다: SSL_CERT_FILE 로 시험용 CA 만 믿게 한다 (lb 인증서는 그 CA 가 발급)
// - 단계마다 constant-arrival-rate: 목표 RPS 를 고정하고, 서버가 느려서 VU 가 모자라면 dropped_iterations 로 남는다
//   (요청을 늦게 보내 목표보다 덜 보내고도 성공처럼 보이는 것을 막는다)
// - 결제 ID 는 파일의 순서대로 돌아가며 고른다: ID 하나는 "ID 수 ÷ RPS" 초마다 한 번 조회된다 (캐시 적중률이 여기에 달림)
// - http_req_duration = 요청을 보내기 시작해 응답을 다 받을 때까지 (TCP·TLS 연결 시간은 빠짐, k6 VM 안에서 잰 경과 시간)
// - 응답 헤더 X-LK-Cache(hit|miss|off|error|skipped|bypass)가 있으면 단계별로 센다 (캐시가 없는 이미지는 헤더가 없음)
import http from 'k6/http';
import exec from 'k6/execution';
import { SharedArray } from 'k6/data';
import { Counter, Rate } from 'k6/metrics';

const BASE = __ENV.BASE;
const RATES = (__ENV.RATES || '100,300,600,1000').split(',').map((x) => Number(x.trim()));
const STEP_SEC = Number(__ENV.STEP_SEC || 60);
const HOLD_SEC = Number(__ENV.HOLD_SEC || 0);       // 마지막 단계에만 더하는 시간
const MAX_VUS = Number(__ENV.MAX_VUS || 300);
const PREFIX = __ENV.STEP_PREFIX || 'st';            // 단계 이름 접두어 (outage 시험은 대기·소진 구간 이름을 따로 줌)

if (!BASE || !__ENV.IDS_FILE) {
  throw new Error('BASE 와 IDS_FILE 환경 변수가 필요합니다');
}
for (const r of RATES) {
  if (!(r > 0 && r <= 3000)) throw new Error(`RATES 값이 이상함: ${r}`);
}

const IDS = new SharedArray('ids', () => open(__ENV.IDS_FILE).split('\n').map((s) => s.trim()).filter((s) => s.length > 0));

const cacheHit = new Rate('lk_cache_hit');           // 헤더가 있을 때만: hit 이면 1
const cacheSeen = new Counter('lk_cache_header');    // 헤더 값별 건수 (tag result)
const badStatus = new Counter('lk_bad_status');      // 200 이 아닌 응답 (tag code, 연결 실패는 0)

function stepNames() {
  return RATES.map((r, i) => `${PREFIX}${i}_${r}`);
}

function buildScenarios() {
  const sc = {};
  let t = 0;
  RATES.forEach((rate, i) => {
    const name = `${PREFIX}${i}_${rate}`;
    const dur = STEP_SEC + (i === RATES.length - 1 ? HOLD_SEC : 0);
    sc[name] = {
      executor: 'constant-arrival-rate',
      exec: 'poll',
      rate,
      timeUnit: '1s',
      duration: `${dur}s`,
      preAllocatedVUs: Math.min(MAX_VUS, Math.max(20, Math.ceil(rate * 0.05))),
      maxVUs: MAX_VUS,
      startTime: `${t}s`,
      gracefulStop: '5s',
      tags: { step: name },
    };
    t += dur;
  });
  return sc;
}

// 단계별 값을 요약에 남기기 위한 "항상 통과" 기준. k6 는 기준이 걸린 태그 조합만 요약에 따로 계산한다
function buildThresholds() {
  const th = {};
  for (const name of stepNames()) {
    th[`http_req_duration{step:${name}}`] = ['max>=0'];
    th[`http_reqs{step:${name}}`] = ['count>=0'];
    th[`http_req_failed{step:${name}}`] = ['rate>=0'];
    th[`dropped_iterations{scenario:${name}}`] = ['count>=0'];
    th[`lk_cache_hit{step:${name}}`] = ['rate>=0'];
    for (const r of ['hit', 'miss', 'off', 'error', 'skipped', 'bypass']) th[`lk_cache_header{step:${name},result:${r}}`] = ['count>=0'];
    for (const c of ['0', '404', '429', '500', '502', '503', '504']) th[`lk_bad_status{step:${name},code:${c}}`] = ['count>=0'];
  }
  return th;
}

export const options = {
  scenarios: buildScenarios(),
  thresholds: buildThresholds(),
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max', 'count'],
  discardResponseBodies: true,
  noConnectionReuse: false,
  userAgent: 'lk-s2-load',
};

export function setup() {
  if (IDS.length === 0) throw new Error('결제 ID 파일이 비어 있음');
  return { t0: Date.now() / 1000, ids: IDS.length };   // k6 VM 시계로 잰 시험 시작 (단계 시작 = t0 + startTime)
}

export function poll() {
  const i = exec.scenario.iterationInTest % IDS.length;
  const res = http.get(`${BASE}/status/${IDS[i]}`, { tags: { name: 'status' }, timeout: '10s' });
  if (res.status !== 200) badStatus.add(1, { code: String(res.status) });
  const c = res.headers['X-Lk-Cache'];
  if (c) {
    cacheHit.add(c === 'hit');
    cacheSeen.add(1, { result: c });
  }
}

function val(data, key, field) {
  const m = data.metrics[key];
  if (!m || !m.values || m.values[field] === undefined) return null;
  return m.values[field];
}

export function handleSummary(data) {
  const steps = stepNames().map((name) => ({
    name,
    reqs: val(data, `http_reqs{step:${name}}`, 'count'),
    dropped: val(data, `dropped_iterations{scenario:${name}}`, 'count') || 0,
    failed_rate: val(data, `http_req_failed{step:${name}}`, 'rate'),
    p50: val(data, `http_req_duration{step:${name}}`, 'med'),
    p95: val(data, `http_req_duration{step:${name}}`, 'p(95)'),
    p99: val(data, `http_req_duration{step:${name}}`, 'p(99)'),
    max: val(data, `http_req_duration{step:${name}}`, 'max'),
    cache_hit_rate: val(data, `lk_cache_hit{step:${name}}`, 'rate'),
    cache: Object.fromEntries(['hit', 'miss', 'off', 'error', 'skipped', 'bypass']
      .map((r) => [r, val(data, `lk_cache_header{step:${name},result:${r}}`, 'count') || 0])),
    // 200 이 아닌 응답의 코드별 건수 (0 = 응답 없이 끊김·시간 초과). 미리 정의한 코드만 집계된다
    bad: Object.fromEntries(Object.keys(data.metrics)
      .filter((k) => k.startsWith(`lk_bad_status{step:${name},code:`))
      .map((k) => [k.slice(k.lastIndexOf(':') + 1, -1), val(data, k, 'count') || 0])),
  }));
  const lines = steps.map((s) => `${s.name}: 요청 ${s.reqs} / 버림 ${s.dropped} / 실패율 ${s.failed_rate} / p95 ${s.p95} ms`);
  const out = { stdout: `${lines.join('\n')}\n` };
  if (__ENV.SUMMARY) out[__ENV.SUMMARY] = JSON.stringify({ steps, setup: data.setup_data || null, raw: data });
  return out;
}
