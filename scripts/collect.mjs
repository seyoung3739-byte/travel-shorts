// 여행 숏폼 자동 수집기
// - 유튜브: YOUTUBE_API_KEY 가 있으면 config.json 의 검색어로 최근 쇼츠를 수집
// - 인스타: IG_USER_ID, IG_ACCESS_TOKEN 이 있으면 config.json 의 해시태그 인기/최신 게시물을 수집
// 결과는 data/feed.json 에 누적 저장된다 (중복 제거, 오래된 항목 정리).

import { readFile, writeFile, mkdir } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const FEED = join(ROOT, 'data', 'feed.json');
const GRAPH = 'https://graph.facebook.com/v21.0';

const config = JSON.parse(await readFile(join(ROOT, 'config.json'), 'utf8'));

let feed = { updatedAt: null, items: [] };
try { feed = JSON.parse(await readFile(FEED, 'utf8')); } catch { /* 첫 실행 */ }
const hashtagIds = { ...(feed.hashtagIds || {}) }; // 해시태그 이름 → ID (바뀌지 않으므로 저장해 재사용)
const { YOUTUBE_API_KEY, IG_USER_ID, IG_ACCESS_TOKEN } = process.env;

// 수집 상태 (홈페이지에 오류/토큰 만료 알림을 띄우는 데 사용)
const status = {};
function note(key, data) { status[key] = { ...(status[key] || {}), ...data }; }
function fail(key, label, e) {
  const prev = status[key]?.errors || [];
  note(key, { errors: [...prev, `${label}: ${e.message}`].slice(0, 5), limited: status[key]?.limited || /\(code (4|17|32|613)\)|request limit/i.test(e.message), expired: status[key]?.expired || /\b190\b|expired|Session has|validating access token/i.test(e.message) });
}

async function getJson(url) {
  const r = await fetch(url);
  const j = await r.json().catch(() => ({}));
  if (!r.ok || j.error) {
    const msg = j.error?.message || r.statusText;
    throw new Error(`${r.status}${j.error?.code ? ' (code ' + j.error.code + ')' : ''} ${msg}`);
  }
  return j;
}

// ISO 8601 duration (PT1M5S) → 초
function seconds(iso) {
  const m = /PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?/.exec(iso || '');
  if (!m) return Infinity;
  return (+m[1] || 0) * 3600 + (+m[2] || 0) * 60 + (+m[3] || 0);
}

async function collectYoutube() {
  if (!YOUTUBE_API_KEY) { console.log('[유튜브] YOUTUBE_API_KEY 없음 → 건너뜀'); note('youtube', { enabled: false }); return []; }
  note('youtube', { enabled: true });
  const after = new Date(Date.now() - config.youtubeDaysBack * 864e5).toISOString();
  const found = new Map(); // videoId → {type, tags}

  for (const { q, type, tag } of config.youtubeQueries) {
    try {
      const p = new URLSearchParams({
        part: 'snippet', type: 'video', videoDuration: 'short', order: 'date',
        q, maxResults: '25', publishedAfter: after, regionCode: 'KR', relevanceLanguage: 'ko', key: YOUTUBE_API_KEY,
      });
      const j = await getJson(`https://www.googleapis.com/youtube/v3/search?${p}`);
      for (const it of j.items || []) {
        const id = it.id?.videoId;
        if (!id) continue;
        const prev = found.get(id);
        if (prev) prev.tags.add(tag);
        else found.set(id, { type, tags: new Set([tag]) });
      }
      console.log(`[유튜브] "${q}" → ${j.items?.length || 0}개`);
    } catch (e) { console.warn(`[유튜브] "${q}" 실패: ${e.message}`); fail('youtube', q, e); }
  }

  // 길이 확인 (search 의 'short' 는 4분 미만이라 쇼츠 길이로 한 번 더 거른다)
  const ids = [...found.keys()];
  const out = [];
  for (let i = 0; i < ids.length; i += 50) {
    try {
      const p = new URLSearchParams({ part: 'snippet,contentDetails', id: ids.slice(i, i + 50).join(','), key: YOUTUBE_API_KEY });
      const j = await getJson(`https://www.googleapis.com/youtube/v3/videos?${p}`);
      for (const v of j.items || []) {
        if (seconds(v.contentDetails?.duration) > config.youtubeMaxSeconds) continue;
        const meta = found.get(v.id);
        out.push({
          id: `yt:${v.id}`, platform: 'yt', kind: 'shorts', embedId: v.id,
          url: `https://www.youtube.com/shorts/${v.id}`,
          type: meta.type, tags: [...meta.tags],
          title: v.snippet.title, author: v.snippet.channelTitle,
          thumb: v.snippet.thumbnails?.high?.url || `https://i.ytimg.com/vi/${v.id}/hqdefault.jpg`,
          publishedAt: v.snippet.publishedAt,
        });
      }
    } catch (e) { console.warn(`[유튜브] 상세 조회 실패: ${e.message}`); fail('youtube', '상세 조회', e); }
  }
  console.log(`[유튜브] 쇼츠 ${out.length}개 수집`);
  note('youtube', { count: out.length });
  return out;
}

async function collectInstagram() {
  if (!IG_USER_ID || !IG_ACCESS_TOKEN) { console.log('[인스타] IG_USER_ID / IG_ACCESS_TOKEN 없음 → 건너뜀'); note('igHashtag', { enabled: false }); return []; }
  note('igHashtag', { enabled: true });
  const out = [];
  const fields = 'id,media_type,media_product_type,permalink,caption,timestamp,like_count,comments_count';

  for (const tag of config.instagramHashtags) {
    try {
      let hid = hashtagIds[tag];
      if (!hid) {
        const s = await getJson(`${GRAPH}/ig_hashtag_search?${new URLSearchParams({ user_id: IG_USER_ID, q: tag, access_token: IG_ACCESS_TOKEN })}`);
        hid = s.data?.[0]?.id;
        if (hid) hashtagIds[tag] = hid;
      }
      if (!hid) { console.warn(`[인스타] #${tag} 해시태그 ID 없음`); continue; }

      for (const edge of ['top_media', 'recent_media']) {
        try {
          // 데이터가 많다고 거절되면(code 1) 개수를 줄여 다시 요청
          let j;
          for (const limit of ['50', '25', '10']) {
            try {
              j = await getJson(`${GRAPH}/${hid}/${edge}?${new URLSearchParams({ user_id: IG_USER_ID, fields, limit, access_token: IG_ACCESS_TOKEN })}`);
              break;
            } catch (e) {
              if (limit === '10' || !/\(code 1\)|reduce the amount/i.test(e.message)) throw e;
            }
          }
          for (const m of j.data || []) {
            const it = igItem(m, [tag], { popular: edge === 'top_media' });
            if (it) out.push(it);
          }
          console.log(`[인스타] #${tag} ${edge} → ${j.data?.length || 0}개`);
        } catch (e) { console.warn(`[인스타] #${tag} ${edge} 실패: ${e.message}`); fail('igHashtag', `#${tag} ${edge}`, e); }
      }
    } catch (e) { console.warn(`[인스타] #${tag} 검색 실패: ${e.message}`); fail('igHashtag', `#${tag}`, e); }
  }
  console.log(`[인스타] 릴스/캐러셀 ${out.length}개 수집`);
  note('igHashtag', { count: out.length });
  return out;
}

// 인스타 게시물 → feed 항목 (릴스/캐러셀만, 단일 사진 제외)
function igItem(m, tags, extra = {}) {
  const sc = /instagram\.com\/(?:[\w.]+\/)?(p|reel|reels|tv)\/([\w-]+)/.exec(m.permalink || '');
  if (!sc) return null;
  const isReel = m.media_product_type === 'REELS' || sc[1] !== 'p';
  const isCarousel = m.media_type === 'CAROUSEL_ALBUM';
  if (!isReel && !isCarousel) return null;
  const kind = isReel ? 'reel' : 'p';
  return {
    id: `ig:${sc[2]}`, platform: 'ig', kind, embedId: sc[2],
    url: `https://www.instagram.com/${kind}/${sc[2]}/`,
    type: isReel ? '릴스' : '캐러셀', tags,
    title: (m.caption || '').split('\n')[0].slice(0, 120),
    likes: m.like_count, comments: m.comments_count,
    publishedAt: m.timestamp, ...extra,
  };
}

// 구독 계정 (Business Discovery): 다른 비즈니스/크리에이터 계정의 최근 게시물
async function collectInstagramAccounts() {
  const accounts = config.instagramAccounts || [];
  if (!accounts.length) return [];
  if (!IG_USER_ID || !IG_ACCESS_TOKEN) { console.log('[인스타 계정] IG_USER_ID / IG_ACCESS_TOKEN 없음 → 건너뜀'); note('igAccounts', { enabled: false }); return []; }
  note('igAccounts', { enabled: true });
  const out = [];
  for (const acc of accounts) {
    const username = (typeof acc === 'string' ? acc : acc.username).replace(/^@/, '');
    const tags = (typeof acc === 'object' && acc.tags) || [];
    try {
      // 이미지 주소(캐러셀 각 장, 릴스 커버)도 함께 받는다. 데이터가 많다고 거절되면 개수를 줄여 재시도.
      const base = 'id,media_type,media_product_type,permalink,caption,timestamp,like_count,comments_count,media_url,thumbnail_url,children{media_type,media_url,thumbnail_url}';
      let j;
      for (const limit of [25, 12, 6]) {
        try {
          const fields = `business_discovery.username(${username}){username,name,media.limit(${limit}){${base}}}`;
          j = await getJson(`${GRAPH}/${IG_USER_ID}?${new URLSearchParams({ fields, access_token: IG_ACCESS_TOKEN })}`);
          break;
        } catch (e) {
          if (limit === 6 || !/\(code 1\)|reduce the amount/i.test(e.message)) throw e;
        }
      }
      const bd = j.business_discovery || {};
      let n = 0;
      for (const m of bd.media?.data || []) {
        const images = (m.children?.data?.length ? m.children.data : [m])
          .map(c => c.media_type === 'VIDEO' ? c.thumbnail_url : c.media_url).filter(Boolean);
        const it = igItem(m, tags, { author: '@' + (bd.username || username), images, thumb: images[0] || m.thumbnail_url });
        if (it) { out.push(it); n++; }
      }
      console.log(`[인스타 계정] @${username} → ${n}개`);
    } catch (e) { console.warn(`[인스타 계정] @${username} 실패: ${e.message}`); fail('igAccounts', '@' + username, e); }
  }
  note('igAccounts', { count: out.length });
  return out;
}

// ---- 병합 ----
const now = new Date().toISOString();
const byId = new Map(feed.items.map(i => [i.id, i]));
const fresh = [...await collectYoutube(), ...await collectInstagram(), ...await collectInstagramAccounts()];
let added = 0;
for (const it of fresh) {
  const prev = byId.get(it.id);
  if (prev) {
    // 태그는 합치고, 좋아요 수 등은 최신값으로
    Object.assign(prev, { ...it, tags: [...new Set([...(prev.tags || []), ...it.tags])], collectedAt: prev.collectedAt, popular: prev.popular || it.popular });
  } else {
    byId.set(it.id, { ...it, collectedAt: now });
    added++;
  }
}

// 해외여행(해외숙소·패키지·쿠팡 트래블) 표시
const ABROAD = new Set(config.abroadTags || []);
for (const it of byId.values()) it.abroad = (it.tags || []).some(t => ABROAD.has(t));

const cutoff = Date.now() - config.keepDays * 864e5;
const items = [...byId.values()]
  .filter(i => new Date(i.publishedAt || i.collectedAt).getTime() >= cutoff)
  .sort((a, b) => new Date(b.publishedAt || b.collectedAt) - new Date(a.publishedAt || a.collectedAt))
  .slice(0, config.maxItems);

await mkdir(dirname(FEED), { recursive: true });
await writeFile(FEED, JSON.stringify({ updatedAt: now, status, hashtagIds, items }, null, 1) + '\n');
console.log(`완료: 새 항목 ${added}개, 전체 ${items.length}개`);
