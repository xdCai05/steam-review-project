const HISTORY_KEY = 'steam-review-agent-history-v1';
const HISTORY_LIMIT = 20;
const EXCHANGE_LIMIT = 25;
const ACTIVITY_LABELS = {
  received: '收到问题', interpret: '识别游戏名称', local: '查找本地游戏库', steam: '搜索 Steam 商店',
  web: '联网查找正式名称', verify: '向 Steam 核验 AppID', store_details: '整理商店资料', import: '导入商店资料',
  backfill_preview: '读取评测覆盖范围并准备补采', quota_preview: '读取已用空间和存储额度',
  trash_preview: '统计日期范围内的评测', similar_reviews: '比较本地评测关键词'
};
const JOB_LABELS = {
  queued: '等待采集', running: '采集中', pausing: '正在暂停', paused: '已暂停',
  completed: '采集完成', limited: '达到容量上限', failed: '采集失败', cancelled: '已结束'
};
const ACTIVE_JOBS = new Set(['queued', 'running', 'pausing', 'paused']);
const formatCount = new Intl.NumberFormat('zh-CN');
const formatStorage = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 });
const formatTrashExpiry = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'
});
const bytesPerMb = 1_000_000;
const storageMb = bytes => bytes > 0 && bytes < 10_000 ? '< 0.01 MB' : `${formatStorage.format(bytes / bytesPerMb)} MB`;
const FLYWHEEL_RIM = 'M64.2 20.4A30 30 0 1 0 71.9 61.8';
const MASCOT = `<button class="review-agent-mascot" type="button" data-pose="idle" aria-label="和吉祥物打个招呼" title="和吉祥物打个招呼">
  <svg viewBox="0 0 100 88" aria-hidden="true" focusable="false" fill="none">
    <defs>
      <radialGradient id="review-mascot-face" cx="34%" cy="25%" r="77%" fx="28%" fy="20%">
        <stop offset="0" stop-color="#fff"/>
        <stop offset=".38" stop-color="#f4f9ff"/>
        <stop offset=".75" stop-color="#dbe9fa"/>
        <stop offset="1" stop-color="#9db9e0"/>
      </radialGradient>
      <linearGradient id="review-mascot-rim" x1="18%" y1="0" x2="79%" y2="100%">
        <stop offset="0" stop-color="#fff"/>
        <stop offset=".27" stop-color="#ebf5ff"/>
        <stop offset=".65" stop-color="#b2cbea"/>
        <stop offset="1" stop-color="#6792ca"/>
      </linearGradient>
      <linearGradient id="review-mascot-link" x1="0" y1="0" x2="0" y2="100%">
        <stop offset="0" stop-color="#fff"/>
        <stop offset=".45" stop-color="#d9e8fb"/>
        <stop offset="1" stop-color="#82a7d8"/>
      </linearGradient>
      <radialGradient id="review-mascot-joint" cx="36%" cy="26%" r="78%">
        <stop offset="0" stop-color="#fff"/>
        <stop offset=".53" stop-color="#dbeafa"/>
        <stop offset="1" stop-color="#759cce"/>
      </radialGradient>
      <linearGradient id="review-mascot-eyes" x1="0" y1="0" x2="0" y2="100%">
        <stop offset="0" stop-color="#405777"/>
        <stop offset=".35" stop-color="#172b45"/>
        <stop offset="1" stop-color="#122033"/>
      </linearGradient>
      <radialGradient id="review-mascot-ground">
        <stop offset="0" stop-color="#436792" stop-opacity=".42"/>
        <stop offset="1" stop-color="#436792" stop-opacity="0"/>
      </radialGradient>
    </defs>
    <ellipse cx="47" cy="84" rx="29" ry="4" fill="url(#review-mascot-ground)"/>
    <g class="mascot-jump">
      <g class="mascot-float">
        <circle cx="47" cy="45" r="30" fill="url(#review-mascot-face)" stroke="#8eabd3" stroke-opacity=".55" stroke-width=".65"/>
        <path d="M28.5 29.5c3.9-5.2 10.4-8.1 16.1-8.5" stroke="#fff" stroke-opacity=".72" stroke-width="2.1" stroke-linecap="round"/>
        <g stroke-linecap="round">
          <path d="${FLYWHEEL_RIM}" transform="translate(0 1.15)" stroke="#4e73a6" stroke-opacity=".68" stroke-width="9.4"/>
          <path d="${FLYWHEEL_RIM}" stroke="#789ac5" stroke-width="9.2"/>
          <path d="${FLYWHEEL_RIM}" stroke="url(#review-mascot-rim)" stroke-width="8"/>
          <path d="M63.3 18.8A31.7 31.7 0 0 0 19.8 28.6" stroke="#fff" stroke-opacity=".68" stroke-width="1.1"/>
        </g>
        <g fill="url(#review-mascot-eyes)">
          <ellipse class="mascot-eye" cx="40" cy="39" rx="2.7" ry="4.4"/>
          <ellipse class="mascot-eye mascot-eye-right" cx="54" cy="39" rx="2.7" ry="4.4"/>
        </g>
        <g stroke="#192d47" stroke-width="2.7" stroke-linecap="round">
          <path class="mascot-smile-left" d="M35.8 40q4.2-7 8.4 0"/>
          <path class="mascot-smile-right" d="M49.8 40q4.2-7 8.4 0"/>
        </g>
        <g class="mascot-linkage" stroke="#5077aa">
          <g transform="translate(21 49)">
            <path class="mascot-upper-link" d="M0-5 Q12-3.8 24-4.1V4.1Q12 3.8 0 5Z" fill="url(#review-mascot-link)" stroke-width="1.2"/>
            <circle r="7.3" fill="url(#review-mascot-joint)" stroke-width="1.3"/>
            <circle r="2.7" fill="url(#review-mascot-face)" stroke-width="1.1"/>
            <path d="M-4.6-2.9a5.3 5.3 0 0 1 5-2.5" stroke="#fff" stroke-opacity=".8" stroke-linecap="round"/>
          </g>
          <g transform="translate(22 56)">
            <g class="mascot-crank">
              <g transform="translate(24 0)">
                <g class="mascot-forearm">
                  <g class="mascot-elbow-idle">
                    <g class="mascot-wave">
                      <path d="M0-3.7Q14-3.4 26-2.7V2.7Q14 3.4 0 3.7Z" fill="url(#review-mascot-link)" stroke-width="1.15"/>
                      <circle cx="26" r="4.2" fill="url(#review-mascot-joint)" stroke-width="1.1"/>
                    </g>
                  </g>
                </g>
                <circle r="6.1" fill="url(#review-mascot-joint)" stroke-width="1.3"/>
                <circle r="1.8" fill="#3d6193" stroke="none"/>
              </g>
            </g>
          </g>
        </g>
      </g>
    </g>
    <g transform="translate(84 16)">
      <g class="mascot-status-badge">
        <circle r="12" fill="url(#review-mascot-face)"/>
        <path class="mascot-status-heart" d="M0 6.7C-2.4 4.4-7 1.4-7-2.4c0-3.5 4.3-4.8 7-1.4 2.7-3.4 7-2.1 7 1.4C7 1.4 2.4 4.4 0 6.7Z" fill="#d6355a"/>
        <path class="mascot-status-star" d="M0-8.7C1.2-3 3-1.2 8.7 0 3 1.2 1.2 3 0 8.7-1.2 3-3 1.2-8.7 0-3-1.2-1.2-3 0-8.7Z" fill="#efb62e"/>
        <g class="mascot-status-like" fill="#2468c4">
          <rect x="-7.4" y="-1.1" width="2.8" height="7.3" rx=".7"/>
          <path d="M-2.8-1.4.2-4.7l.3-2.4c.1-.8 1.7-.6 2.2.2.5.9.2 2.8-.2 4.1h3.9c1 0 1.6.9 1.4 1.7l-1.2 5.4c-.2 1.1-.8 1.7-1.9 1.7H-.2c-1.2 0-1.9-.3-2.6-.7Z"/>
        </g>
        <path class="mascot-status-done" d="m-6.3.1 4.1 4.2 8.6-9" stroke="#208143" stroke-width="3.1" stroke-linecap="round" stroke-linejoin="round"/>
      </g>
    </g>
  </svg>
</button>`;

function loadHistory() {
  try {
    const history = JSON.parse(localStorage.getItem(HISTORY_KEY));
    return Array.isArray(history) ? history : [];
  } catch {
    return [];
  }
}

function saveHistory(chats) {
  try {
    localStorage.setItem(HISTORY_KEY, JSON.stringify(chats.filter(chat => chat.turns.length).slice(0, HISTORY_LIMIT)));
  } catch {
    // Keep the current conversation usable when browser storage is unavailable.
  }
}

async function readAgentReply(response, onStage) {
  if (!response.headers.get('Content-Type')?.startsWith('application/x-ndjson') || !response.body) {
    const data = await response.json();
    if (!response.ok) throw Object.assign(new Error(data.error || '查询失败，请稍后再试。'), { code: data.code });
    return data;
  }
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = '';
  try {
    while (true) {
      const {done, value} = await reader.read();
      if (done) break;
      buffer += value;
      const lines = buffer.split('\n');
      buffer = lines.pop();
      for (const line of lines) {
        if (!line.trim()) continue;
        const event = JSON.parse(line);
        if (event.error) throw Object.assign(new Error(event.error), { code: event.code });
        if (event.reply) return event.reply;
        if (Object.hasOwn(ACTIVITY_LABELS, event.stage)) onStage(event.stage);
      }
    }
    throw new Error('查询提前结束，请稍后再试。');
  } finally {
    await reader.cancel().catch(() => {});
  }
}

function activityElapsed(activity) {
  const seconds = Math.max(0, Math.floor((activity.elapsed ?? Date.now() - activity.startedAt) / 1000));
  return seconds < 60 ? `${seconds} 秒` : `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`;
}

function updateActivity(details, activity, finished) {
  const latestStage = activity.stages.at(-1);
  const label = details.querySelector('.review-agent-activity-label');
  const time = details.querySelector('.review-agent-activity-time');
  const activeLabel = latestStage === 'received' ? '正在处理问题' : `正在${ACTIVITY_LABELS[latestStage]}`;
  const labelText = finished ? '用时' : activeLabel;
  const timeText = `${finished ? ' ' : ' · '}${activityElapsed(activity)}`;
  if (label.textContent !== labelText) label.textContent = labelText;
  if (time.textContent !== timeText) time.textContent = timeText;

  const list = details.querySelector('ol');
  if (list.children.length === activity.stages.length) return;
  list.replaceChildren(...activity.stages.map((stage, index) => {
    const row = document.createElement('li');
    row.textContent = ACTIVITY_LABELS[stage];
    if (!finished && index === activity.stages.length - 1) row.setAttribute('aria-current', 'step');
    return row;
  }));
}

function activityPanel(activity, finished = false) {
  const details = document.createElement('details');
  details.className = 'review-agent-activity';
  details.toggleAttribute('data-pending', !finished);
  details.innerHTML = '<summary><span class="review-agent-activity-label"></span>' +
    '<span class="review-agent-activity-time" aria-live="off"></span></summary><ol></ol>';
  updateActivity(details, activity, finished);
  return details;
}

function storePrice(price) {
  if (price?.is_free) return '免费';
  if (!Number.isInteger(price?.price_final) || !/^[A-Z]{3}$/.test(price.currency)) return '';
  return new Intl.NumberFormat('zh-CN', { style: 'currency', currency: price.currency }).format(price.price_final / 100);
}

function gameCardLayout(game) {
  const card = document.createElement('li');
  card.className = 'review-agent-game-card';
  if (game.has_cover || game.store?.image) {
    const cover = document.createElement('img');
    cover.src = game.has_cover ? `/cover/${Number(game.appid)}` : game.store.image;
    cover.alt = '';
    cover.loading = 'lazy';
    cover.referrerPolicy = 'no-referrer';
    cover.addEventListener('error', () => {
      if (game.store?.image && cover.getAttribute('src') !== game.store.image) cover.src = game.store.image;
      else cover.remove();
    });
    card.append(cover);
  }

  const body = document.createElement('div');
  body.className = 'review-agent-game-body';
  const heading = document.createElement('h3');
  heading.textContent = game.name;
  body.append(heading);
  card.append(body);
  return { card, body };
}

function gameCard(game, included, onSelect) {
  const { card, body } = gameCardLayout(game);
  const meta = document.createElement('p');
  meta.className = 'review-agent-game-meta';
  meta.textContent = [`AppID ${game.appid}`, game.store?.release_date, game.store?.developers?.join('、'),
    game.store?.genres?.join(' / ')].filter(Boolean).join(' · ');
  body.append(meta);
  if (game.store?.description) {
    const description = document.createElement('p');
    description.className = 'review-agent-game-description';
    description.textContent = game.store.description;
    body.append(description);
  }

  const actions = document.createElement('div');
  actions.className = 'review-agent-game-actions';
  const price = storePrice(game.store?.price);
  if (price) {
    const amount = document.createElement('span');
    const region = game.store.price.region;
    amount.textContent = region ? `${price} · ${region}` : price;
    amount.className = 'review-agent-game-price';
    actions.append(amount);
  }
  const store = document.createElement('a');
  store.href = `https://store.steampowered.com/app/${Number(game.appid)}/`;
  store.target = '_blank';
  store.rel = 'noopener noreferrer';
  store.textContent = 'Steam 商店';
  store.setAttribute('aria-label', `Steam 商店 · ${game.name}`);
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'button button--primary';
  button.textContent = included ? '查看本地数据' : '确认加入游戏清单';
  button.setAttribute('aria-label', `${button.textContent} · ${game.name}（AppID ${game.appid}）`);
  button.addEventListener('click', onSelect);
  actions.append(store, button);
  body.append(actions);
  return card;
}

function similarGameCard(game, detailsUrl) {
  const { card, body } = gameCardLayout(game);
  const reason = document.createElement('p');
  reason.className = 'review-agent-game-reason';
  reason.textContent = game.reason;
  const keywords = document.createElement('dl');
  keywords.className = 'review-agent-game-keywords';
  const label = document.createElement('dt');
  label.textContent = '共同关键词';
  const terms = document.createElement('dd');
  for (const word of game.keywords) {
    const term = document.createElement('span');
    term.textContent = word;
    terms.append(term);
  }
  keywords.append(label, terms);
  const details = document.createElement('a');
  details.href = detailsUrl;
  details.textContent = '查看游戏详情';
  details.setAttribute('aria-label', `查看游戏详情 · ${game.name}`);
  body.append(keywords, reason, details);
  return card;
}

function backfillCard(plan, onConfirm) {
  const card = document.createElement('section');
  card.className = 'review-agent-operation';
  const form = document.createElement('form');
  form.className = 'review-agent-backfill-form';
  form.innerHTML = `<h3></h3><dl class="review-agent-operation-facts">
    <div><dt>已有评测覆盖范围</dt><dd></dd></div>
    <div><dt>补采发表日期（北京时间，含首尾）</dt><dd>
      <div class="review-agent-period">
        <label>开始日期<input type="date" name="start" required></label>
        <label>结束日期<input type="date" name="end" required></label>
      </div>
    </dd></div></dl>
    <button class="button button--primary" type="submit">确认加入采集队列</button>
    <p class="review-agent-operation-error" role="status"></p>`;
  form.querySelector('h3').textContent = `${plan.name} · 按日期补采`;
  form.querySelector('dd').textContent = plan.first && plan.last ?
    `${plan.first} 至 ${plan.last} · ${formatCount.format(plan.total)} 条` : '暂无已入库评测';
  const start = form.elements.start;
  const end = form.elements.end;
  start.value = plan.start;
  end.value = plan.end;
  start.max = end.max = plan.today;
  form.addEventListener('submit', event => {
    event.preventDefault();
    const error = form.querySelector('.review-agent-operation-error');
    if (start.value > end.value) {
      error.textContent = '开始日期不能晚于结束日期';
      return;
    }
    onConfirm({ start: start.value, end: end.value }, form);
  });
  card.append(form);
  return card;
}

function quotaCard(plan, onConfirm) {
  const card = document.createElement('section');
  card.className = 'review-agent-operation';
  card.innerHTML = `<h3></h3><dl class="review-agent-operation-facts review-agent-quota-facts">
    <div><dt>已用空间</dt><dd></dd></div>
    <div><dt>当前额度</dt><dd></dd></div>
    <div><dt>最高额度</dt><dd></dd></div>
    </dl>`;
  card.querySelector('h3').textContent = `${plan.name} · 存储额度`;
  const current = plan.result_bytes ?? plan.quota_bytes;
  const facts = [storageMb(plan.used_bytes), storageMb(current), storageMb(plan.max_quota_mb * bytesPerMb)];
  card.querySelectorAll('dd').forEach((field, index) => { field.textContent = facts[index]; });

  const minMB = Math.floor(current / bytesPerMb) + 1;
  if (plan.result_bytes != null || minMB > plan.max_quota_mb) {
    const result = document.createElement('p');
    result.className = 'review-agent-quota-result';
    result.setAttribute('role', 'status');
    result.textContent = plan.result_bytes != null ? `扩容已确认，当前额度为 ${storageMb(plan.result_bytes)}` : '已达最高可调整额度';
    card.append(result);
    return card;
  }

  const form = document.createElement('form');
  form.className = 'review-agent-quota-form';
  form.innerHTML = `<div class="review-agent-period">
    <label>新额度（MB）<input type="number" name="megabytes" inputmode="numeric" step="1" required></label>
    <button class="button button--primary" type="submit">确认扩容</button>
  </div><p class="review-agent-operation-error" role="status"></p>`;
  const amount = form.elements.megabytes;
  amount.min = minMB;
  amount.max = plan.max_quota_mb;
  amount.value = plan.megabytes ?? '';
  amount.placeholder = `${minMB}–${plan.max_quota_mb}`;
  form.addEventListener('submit', event => {
    event.preventDefault();
    onConfirm(amount.valueAsNumber, form);
  });
  card.append(form);
  return card;
}

function trashCard(plan, { onPreview, onConfirm, detailsUrl }) {
  const card = document.createElement('section');
  card.className = 'review-agent-operation';
  const title = document.createElement('h3');
  title.textContent = `${plan.name} · 评测回收站`;
  card.append(title);

  if (plan.result) {
    const period = document.createElement('p');
    period.textContent = `评测发表日期 ${plan.start} 至 ${plan.end}`;
    const result = document.createElement('p');
    result.className = 'review-agent-trash-result';
    result.setAttribute('role', 'status');
    result.textContent = `已将 ${formatCount.format(plan.result.review_count)} 条评测移入回收站。`;
    const expiry = document.createElement('p');
    expiry.textContent = `恢复截止时间为北京时间 ${formatTrashExpiry.format(plan.result.expires_at * 1000)}。到期后自动清理。`;
    const link = document.createElement('a');
    link.href = detailsUrl;
    link.textContent = '前往游戏详情的评测回收站';
    card.append(period, result, expiry, link);
    return card;
  }

  const form = document.createElement('form');
  form.innerHTML = `<dl class="review-agent-operation-facts">
    <div><dt>评测发表日期（北京时间，含首尾）</dt><dd class="review-agent-period">
      <label>开始日期<input type="date" name="start" required></label>
      <label>结束日期<input type="date" name="end" required></label>
    </dd></div>
    <div><dt>受影响的评测</dt><dd class="review-agent-trash-count" role="status"></dd></div>
  </dl>
  <p class="review-agent-trash-note">移入回收站后保留 7 天，期间可恢复，到期后自动清理。</p>
  <div class="review-agent-trash-actions">
    <button class="button" type="submit">预览条数</button>
    <button class="button button--danger" type="button" hidden>确认移入回收站</button>
  </div>
  <p class="review-agent-operation-error" role="status"></p>`;
  const { start, end } = form.elements;
  start.value = plan.start;
  end.value = plan.end;
  start.max = end.max = plan.today;
  const preview = form.querySelector('[type="submit"]');
  const confirm = form.querySelector('[type="button"]');
  const count = form.querySelector('.review-agent-trash-count');
  const error = form.querySelector('.review-agent-operation-error');
  const matchesPreview = () => plan.count != null && start.value === plan.start && end.value === plan.end;

  function showCount() {
    const current = matchesPreview();
    count.textContent = current ? `${formatCount.format(plan.count)} 条` : '等待预览';
    confirm.hidden = !current || plan.count === 0;
  }

  form.addEventListener('input', () => {
    error.textContent = '';
    showCount();
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (preview.disabled) return;
    if (start.value > end.value) {
      error.textContent = '开始日期不能晚于结束日期';
      return;
    }
    start.disabled = end.disabled = preview.disabled = confirm.disabled = true;
    count.textContent = '正在统计…';
    error.textContent = '';
    try {
      await onPreview({ start: start.value, end: end.value });
    } catch (failure) {
      error.textContent = failure.message;
    } finally {
      start.disabled = end.disabled = preview.disabled = confirm.disabled = false;
      showCount();
    }
  });
  confirm.addEventListener('click', () => {
    if (matchesPreview() && plan.count > 0) onConfirm(form, confirm);
  });
  showCount();
  card.append(form);
  return card;
}

export function mountReviewAgent(app, { signal, route, icon }) {
  const composeIcon = icon('<path d="M12 5H6a2 2 0 0 0-2 2v11a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2v-6M9 15l.7-3.2L17.5 4l2.5 2.5-7.8 7.8L9 15Z"/>');
  const sendIcon = icon('<path d="M12 19V5m-6 6 6-6 6 6"/>');
  app.innerHTML = `<section class="review-agent" aria-labelledby="review-agent-heading">
    <aside class="review-agent-rail" aria-label="聊天导航">
      <div class="review-agent-rail-head">
        <h1 id="review-agent-heading">AI 助手</h1>
        <button class="button review-agent-new" type="button">${composeIcon}新聊天</button>
      </div>
      <details class="review-agent-history">
        <summary>最近聊天</summary>
        <ul aria-label="最近聊天"></ul>
        <p>暂无聊天记录</p>
      </details>
    </aside>
    <div class="review-agent-content">
      ${MASCOT}
      <div class="review-agent-messages" role="log" aria-label="问答记录" tabindex="0"></div>
      <div class="review-agent-composer">
        <div class="review-agent-welcome">
          <h2>想查哪款游戏？</h2>
          <p>查 Steam AppID、管理本地评测，也可以推荐相似游戏。</p>
        </div>
        <form class="review-agent-form">
          <div class="review-agent-input">
            <textarea rows="1" maxlength="300" required aria-label="游戏数据问题"
              placeholder="例如：影之刃零收录了多少条评测？"></textarea>
            <button class="button review-agent-send" type="submit" aria-label="发送" title="发送">
              ${sendIcon}<span class="review-agent-spinner" aria-hidden="true"></span>
            </button>
          </div>
          <p class="review-agent-status" role="status"></p>
          <p class="review-agent-note">问题会发送给 DeepSeek，评测数据在本地查询。</p>
        </form>
      </div>
    </div>
  </section>`;
  const content = app.querySelector('.review-agent-content');
  const messages = app.querySelector('.review-agent-messages');
  const history = app.querySelector('.review-agent-history');
  const historyList = history.querySelector('ul');
  const form = app.querySelector('.review-agent-form');
  const input = form.querySelector('textarea');
  const examplePrompt = input.placeholder;
  const send = form.querySelector('button[type="submit"]');
  const mascot = content.querySelector('.review-agent-mascot');
  const status = form.querySelector('.review-agent-status');
  const pending = new Map();
  const errors = new Map();
  const changesInFlight = new Set();
  const jobChecks = new Set();
  const jobViews = new Map();
  const jobs = new Map();
  let chats = loadHistory();
  let active = null;
  let mascotTimer;
  const activityClock = setInterval(refreshActivity, 1000);
  const jobsClock = setInterval(refreshJobs, 3500);

  const wideLayout = matchMedia('(min-width: 981px)');
  const syncHistory = () => { history.open = wideLayout.matches; };
  wideLayout.addEventListener('change', syncHistory, { signal });
  syncHistory();

  function settledMascotPose() {
    return !errors.has(active) && active?.turns.at(-1)?.reply.game ? 'done' : 'idle';
  }

  function setMascot(pose, duration) {
    clearTimeout(mascotTimer);
    mascot.dataset.pose = pose;
    if (duration) mascotTimer = setTimeout(() => setMascot(settledMascotPose()), duration);
  }

  mascot.addEventListener('click', () => {
    const pose = mascot.dataset.pose;
    if (pose === 'idle' || pose === 'done') setMascot('wave', 1250);
  });
  signal.addEventListener('abort', () => {
    clearTimeout(mascotTimer);
    clearInterval(activityClock);
    clearInterval(jobsClock);
  }, { once: true });

  function renderHistory() {
    historyList.replaceChildren();
    for (const chat of chats.slice(0, HISTORY_LIMIT)) {
      const item = document.createElement('li');
      const button = document.createElement('button');
      button.type = 'button';
      button.title = chat.title;
      button.textContent = chat.title;
      if (chat === active) button.setAttribute('aria-current', 'true');
      button.addEventListener('click', () => selectChat(chat));
      item.append(button);
      historyList.append(item);
    }
    history.querySelector('p').hidden = chats.length > 0;
  }

  function addMessage(author, text) {
    const message = document.createElement('article');
    message.className = 'review-agent-message';
    message.dataset.author = author;
    if (author === 'assistant') {
      const label = document.createElement('strong');
      label.textContent = 'AI 助手';
      message.append(label);
    }
    const body = document.createElement('p');
    body.textContent = text;
    message.append(body);
    messages.append(message);
    return message;
  }

  function addReply(data) {
    const answer = addMessage('assistant', data.answer);
    if (data.game) {
      const link = document.createElement('a');
      link.href = route('game/' + data.game.appid);
      link.textContent = '查看游戏详情';
      answer.append(link);
    }
    if (data.backfill) {
      const plan = data.backfill;
      if (plan.job) answer.append(backfillJobCard(plan));
      else answer.append(backfillCard(plan, (dates, form) => {
        confirmGameData(plan, { action: 'backfill', ...dates, request_id: plan.request_id }, form,
          '正在入队…', result => { plan.job = { id: result.id, ...dates }; });
      }));
    }
    if (data.quota) {
      const plan = data.quota;
      answer.append(quotaCard(plan, (megabytes, form) => {
        confirmGameData(plan, { action: 'quota', megabytes }, form,
          '正在扩容…', result => { plan.result_bytes = result.quota_bytes; });
      }));
    }
    if (data.trash) {
      const plan = data.trash;
      answer.append(trashCard(plan, {
        detailsUrl: route('game/' + plan.appid),
        async onPreview(dates) {
          const params = new URLSearchParams(dates);
          const response = await fetch(`/api/games/${plan.appid}/trash-preview?${params}`, { signal });
          const result = await response.json();
          if (!response.ok) throw new Error(result.error || '无法预览，请稍后重试');
          Object.assign(plan, dates, { count: result.count, request_id: result.request_id });
          saveHistory(chats);
        },
        onConfirm(form, button) {
          const { start, end, count, request_id } = plan;
          confirmGameData(plan, { action: 'trash', start, end, count, request_id }, form,
            '正在移入…', result => { plan.result = result; }, button);
        }
      }));
    }
    if (data.similar?.length) {
      const recommendations = document.createElement('ul');
      recommendations.className = 'review-agent-choices review-agent-recommendations';
      recommendations.setAttribute('aria-label', '相似游戏推荐');
      recommendations.append(...data.similar.map(game => similarGameCard(game, route('game/' + game.appid))));
      answer.append(recommendations);
    }
    if (data.choices?.length) {
      const options = document.createElement('ul');
      options.className = 'review-agent-choices';
      for (const game of data.choices) {
        if (data.backfill_selection || data.quota_selection || data.trash_selection || data.similar_selection) {
          const choice = document.createElement('li');
          const button = document.createElement('button');
          button.type = 'button';
          button.className = 'button';
          button.textContent = `${game.name}（AppID ${game.appid}）`;
          button.addEventListener('click', () => {
            if (data.similar_selection) ask({ appid: game.appid, similar: true }, `查找与《${game.name}》相似的游戏`);
            else if (data.trash_selection) ask({ appid: game.appid, trash: data.trash_selection }, `预览《${game.name}》要移入回收站的评测`);
            else if (data.backfill_selection) ask({ appid: game.appid, backfill: data.backfill_selection }, `补采《${game.name}》`);
            else ask({ appid: game.appid, quota: data.quota_selection }, `查看《${game.name}》的存储额度`);
          });
          choice.append(button);
          options.append(choice);
          continue;
        }
        const included = game.in_overview !== false || chats.some(chat => chat.turns.some(
          turn => turn.reply.added_appid === game.appid));
        options.append(gameCard(game, included, () => ask({ appid: game.appid },
          included ? game.name : `加入《${game.name}》`, !included)));
      }
      answer.append(options);
    }
  }

  async function confirmGameData(plan, payload, form, loadingText, onSuccess, submit = form.querySelector('button')) {
    const key = plan.request_id ?? `${payload.action}:${plan.appid}`;
    const error = form.querySelector('.review-agent-operation-error');
    if (changesInFlight.has(key)) {
      error.textContent = '该操作正在处理中';
      return;
    }
    const buttonText = submit.textContent;
    const fields = Array.from(form.querySelectorAll('input,button'));
    changesInFlight.add(key);
    fields.forEach(field => { field.disabled = true; });
    submit.textContent = loadingText;
    error.textContent = '';
    try {
      const response = await fetch(`/api/games/${plan.appid}/data`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, signal,
        body: JSON.stringify(payload)
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || '操作未完成，请稍后重试');
      onSuccess(result);
      saveHistory(chats);
      if (!signal.aborted) renderThread();
    } catch (failure) {
      if (!signal.aborted) error.textContent = failure.message;
    } finally {
      changesInFlight.delete(key);
      fields.forEach(field => { field.disabled = false; });
      submit.textContent = buttonText;
    }
  }

  function updateJobStatus(id) {
    const job = jobs.get(id);
    for (const state of jobViews.get(id) ?? []) {
      if (!job) continue;
      const text = [JOB_LABELS[job.status] || '状态未知'];
      if (job.status === 'queued' && job.worker_online === false) text.push('采集后端未启动');
      if (job.progress?.inserted > 0) text.push(`已新增 ${formatCount.format(job.progress.inserted)} 条`);
      if (job.message && !text.includes(job.message)) text.push(job.message);
      const value = text.join(' · ');
      if (state.textContent !== value) state.textContent = value;
    }
  }

  function backfillJobCard(plan) {
    const card = document.createElement('section');
    card.className = 'review-agent-operation';
    card.innerHTML = '<h3>补采任务已加入队列</h3><p></p><p class="review-agent-backfill-state" role="status">正在读取任务状态…</p>';
    card.querySelector('p').textContent = `${plan.name} · ${plan.job.start} 至 ${plan.job.end}`;
    const nodes = jobViews.get(plan.job.id) ?? [];
    jobViews.set(plan.job.id, [...nodes, card.querySelector('.review-agent-backfill-state')]);
    updateJobStatus(plan.job.id);
    return card;
  }

  async function refreshJob(id) {
    if (jobChecks.has(id)) return;
    jobChecks.add(id);
    try {
      const response = await fetch(`/api/review-jobs/${id}`, { signal });
      const job = await response.json();
      if (!response.ok) throw new Error(job.error || '暂时无法读取任务状态');
      jobs.set(id, job);
      updateJobStatus(id);
    } catch (error) {
      if (!signal.aborted && !jobs.has(id)) {
        for (const state of jobViews.get(id) ?? []) state.textContent = error.message;
      }
    } finally {
      jobChecks.delete(id);
    }
  }

  function refreshJobs() {
    for (const id of jobViews.keys()) {
      if (!jobs.has(id) || ACTIVE_JOBS.has(jobs.get(id).status)) refreshJob(id);
    }
  }

  function refreshActivity() {
    const request = pending.get(active);
    if (request) {
      const panel = messages.querySelector('.review-agent-activity[data-pending]');
      if (panel) updateActivity(panel, request, false);
    }
  }

  function renderThread(completed = false) {
    messages.replaceChildren();
    jobViews.clear();
    for (const turn of active?.turns ?? []) {
      addMessage('user', turn.question);
      if (turn.activity) messages.append(activityPanel(turn.activity, true));
      addReply(turn.reply);
    }
    const request = pending.get(active);
    if (request) {
      addMessage('user', request.label);
      messages.append(activityPanel(request));
    }
    content.toggleAttribute('data-conversation', messages.childElementCount > 0);
    const error = errors.get(active);
    status.textContent = error?.message ?? '';
    status.classList.toggle('error', Boolean(error));
    const querying = Boolean(request);
    input.placeholder = querying ? '' : examplePrompt;
    send.disabled = querying;
    send.toggleAttribute('data-loading', querying);
    if (request) setMascot('thinking');
    else if (completed) setMascot('like', 940);
    else setMascot(settledMascotPose());
    const latestMessage = messages.lastElementChild;
    if (latestMessage?.querySelector('.review-agent-recommendations')) {
      messages.scrollTop += latestMessage.getBoundingClientRect().top - messages.getBoundingClientRect().top - 12;
    } else {
      messages.scrollTop = messages.scrollHeight;
    }
    refreshJobs();
  }

  function selectChat(chat) {
    active = chat;
    input.value = errors.get(chat)?.question ?? '';
    if (!wideLayout.matches) history.open = false;
    renderHistory();
    renderThread();
    input.focus({ preventScroll: true });
  }

  async function ask(payload, label, importing = false) {
    if (pending.has(active)) return;
    if (!active) {
      active = { title: label, turns: [] };
      chats.unshift(active);
    }
    const chat = active;
    const request = { label, startedAt: Date.now(), stages: [importing ? 'import' : 'received'] };
    pending.set(chat, request);
    errors.delete(chat);
    renderHistory();
    renderThread();
    let completed = false;
    try {
      const response = await fetch(importing ? '/api/steam-games/import' : '/api/review-agent', {
        method: 'POST', headers: {
          'Content-Type': 'application/json', 'Accept': importing ? 'application/json' : 'application/x-ndjson'
        }, body: JSON.stringify(payload), signal
      });
      const data = await readAgentReply(response, stage => {
        if (request.stages.at(-1) !== stage) request.stages.push(stage);
        if (chat === active) refreshActivity();
      });
      if (signal.aborted) return;
      const reply = importing ? {
        answer: `已将《${data.name}》（Steam AppID ${data.appid}）加入游戏清单。`,
        game: data, added_appid: data.appid, query: String(data.appid)
      } : data;
      chat.turns.push({ question: label, reply, activity: { stages: request.stages, elapsed: Date.now() - request.startedAt } });
      chat.turns = chat.turns.slice(-EXCHANGE_LIMIT);
      chats = [chat, ...chats.filter(item => item !== chat)];
      saveHistory(chats);
      completed = Boolean(reply.game || reply.choices?.length || reply.similar?.length);
    } catch (error) {
      if (!signal.aborted) {
        errors.set(chat, { message: error.message, question: payload.question });
        if (chat === active && error.code === 'missing_deepseek_api_key') window.alert(error.message);
        if (chat === active && payload.question && !input.value) input.value = payload.question;
      }
    } finally {
      pending.delete(chat);
      if (!signal.aborted) {
        renderHistory();
        if (chat === active) renderThread(completed);
      }
    }
  }

  app.querySelector('.review-agent-new').addEventListener('click', () => selectChat(null));
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      form.requestSubmit();
    }
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    const question = input.value.trim();
    if (!question || pending.has(active)) return;
    input.value = '';
    const previousGame = active?.turns.findLast(turn => turn.reply.query)?.reply.query;
    ask(previousGame ? { question, previous_game: previousGame } : { question }, question);
  });
  renderHistory();
}
