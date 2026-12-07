const JOB_STATES = {
  queued: '等待采集', running: '采集中', pausing: '正在暂停', paused: '已暂停',
  completed: '采集完成', limited: '达到容量上限', failed: '采集失败', cancelled: '已结束'
};
const ACTIVE_JOBS = new Set(['queued', 'running', 'pausing', 'paused']);
const mb = bytes => new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 }).format(bytes / 1_000_000);
const expiryFormat = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23'
});

function dateFields(prefix) {
  return `<label for="${prefix}-start">开始日期<input id="${prefix}-start" name="start" type="date" required></label>
    <label for="${prefix}-end">结束日期<input id="${prefix}-end" name="end" type="date" required></label>`;
}

export function mountGameData(container, similar, { game, endpoint, signal, get, esc, day, count, pct, route, updateDetails }) {
  container.innerHTML = `<section class="panel game-data-panel" aria-labelledby="game-data-title">
    <h2 id="game-data-title">游戏数据概况</h2>
    <div class="metrics game-data-metrics" id="game-data-metrics"></div>
    <p class="game-data-note" id="game-data-feedback" role="status"></p>
    <div class="game-data-tools">
      <details><summary>按日期补采</summary><div class="game-data-body">
        <p>按北京时间选择发表日期，已有评测按 ID 去重。</p>
        <form class="game-data-form" data-operation="backfill">${dateFields('backfill')}
          <button class="button button--primary" type="submit">加入采集队列</button></form>
      </div></details>
      <details><summary>存储额度</summary><div class="game-data-body">
        <p id="game-data-quota-note"></p>
        <form class="game-data-form" data-operation="quota">
          <label for="game-quota">新额度（MB）<input id="game-quota" name="megabytes" type="number" step="1" required></label>
          <button class="button button--primary" id="game-quota-submit" type="submit">提高额度</button>
        </form>
        <button class="button" id="game-resume-limited" type="button" hidden>按新额度续采</button>
      </div></details>
      <details><summary>评测回收站 <span id="game-trash-count"></span></summary><div class="game-data-body">
        <p>选择评测发表日期。移入后保留 7 天，可在到期前恢复。</p>
        <form class="game-data-form" data-operation="preview">${dateFields('trash')}
          <button class="button" type="submit">预览影响</button></form>
        <div class="game-data-preview" id="game-trash-preview" hidden>
          <p id="game-trash-preview-note" role="status"></p>
          <button class="button button--danger" type="button" id="game-trash-confirm">移入回收站</button>
        </div>
        <ul class="game-trash-list" id="game-trash-list" aria-label="回收站批次"></ul>
      </div></details>
    </div>
  </section>`;
  similar.innerHTML = `<section class="panel game-similar-panel" aria-labelledby="game-similar-title">
    <div class="panel-head"><h2 id="game-similar-title">相似游戏</h2>
      <button class="button" type="button">查找相似游戏</button></div>
    <p class="game-data-note" role="status"></p>
    <ul class="game-similar-list"></ul>
  </section>`;
  const feedback = container.querySelector('#game-data-feedback');
  const trash = container.querySelector('#game-trash-list');
  const preview = container.querySelector('#game-trash-preview');
  const confirm = container.querySelector('#game-trash-confirm');
  const quotaInput = container.querySelector('#game-quota');
  const quotaSubmit = container.querySelector('#game-quota-submit');
  const resume = container.querySelector('#game-resume-limited');
  const similarButton = similar.querySelector('button');
  let pending;
  let data;
  let trashPreview;
  let requestInProgress = false;
  let serverOffset = 0;
  let similarRevision = 0;

  function show(message, error = false) {
    feedback.textContent = message;
    feedback.classList.toggle('error', error);
  }

  function clearPreview() {
    trashPreview = null;
    preview.hidden = true;
  }

  function updateCountdown() {
    for (const timer of trash.querySelectorAll('[data-expires]')) {
      const remaining = Number(timer.dataset.expires) * 1000 - (Date.now() + serverOffset);
      const minutes = Math.max(1, Math.ceil(remaining / 60_000));
      const hours = Math.ceil(minutes / 60);
      const countdown = hours >= 24 ? `${Math.floor(hours / 24)} 天 ${hours % 24} 小时` :
        minutes >= 60 ? `${hours} 小时` : `${minutes} 分钟`;
      timer.textContent = remaining <= 0 ? '已到期，等待清理' : `剩余 ${countdown}`;
      const button = timer.closest('li').querySelector('button');
      button.disabled = requestInProgress || remaining <= 0;
    }
  }

  function renderOverview() {
    const { total, first, last, used_bytes, quota_bytes, job } = data;
    const coverage = first == null ? '暂无入库记录' : `${day(first)} 至 ${day(last)}`;
    const selection = job?.window_start == null ? '' : `${day(job.window_start)} 至 ${day(job.window_end - 1)}`;
    const features = [
      ['入库评测', `${count(total)} 条`], ['样本推荐比例', pct(game.positive, game.rated)],
      ['评测覆盖日期', coverage], ['已用空间 / 额度', `${mb(used_bytes)} / ${mb(quota_bytes)} MB`],
      ['采集任务', job ? JOB_STATES[job.status] || job.status : '暂无任务', selection]
    ];
    container.querySelector('#game-data-metrics').innerHTML = features.map(([label, text, note]) =>
      `<div><span>${esc(label)}</span><strong>${esc(text)}</strong>${note ? `<span>${esc(note)}</span>` : ''}</div>`).join('');
    for (const field of container.querySelectorAll('input[type="date"]')) field.max = data.today;
    quotaInput.min = Math.floor(quota_bytes / 1_000_000) + 1;
    quotaInput.max = data.max_quota_mb;
    const atCeiling = Number(quotaInput.min) > data.max_quota_mb;
    quotaInput.disabled = quotaSubmit.disabled = atCeiling;
    const preferredQuota = Math.min(data.max_quota_mb, Math.ceil(quota_bytes / 1_000_000) + 100);
    if (!quotaInput.value || Number(quotaInput.value) < Number(quotaInput.min)) quotaInput.value = preferredQuota;
    container.querySelector('#game-data-quota-note').textContent = atCeiling ?
      `当前额度已达到配置上限 ${count(data.max_quota_mb)} MB。` : `单款游戏最多可申请 ${count(data.max_quota_mb)} MB。`;
    resume.hidden = !data.can_resume;
    container.querySelector('#game-trash-count').textContent = data.trash.length ? `· ${count(data.trash.length)} 批` : '';
    const rows = data.trash.map(batch => `<li>
      <div><strong>${count(batch.review_count)} 条评测</strong>
      <span>${day(batch.start_ts)} 至 ${day(batch.end_ts - 1)} · ${expiryFormat.format(new Date(batch.expires_at * 1000))} 到期</span>
      <span data-expires="${batch.expires_at}"></span></div>
      <button class="button" type="button" data-restore="${esc(batch.id)}">恢复</button></li>`).join('');
    if (trash.dataset.batches !== rows) {
      trash.dataset.batches = rows;
      trash.innerHTML = rows || '<li class="game-data-note">回收站为空</li>';
    }
    updateCountdown();
  }

  async function refresh() {
    const updated = await get(endpoint + '/data', signal);
    if (signal.aborted) return;
    const detailsChanged = updated.total !== game.total || updated.first !== game.first || updated.last !== game.last ||
      (data?.job && data.job.status !== updated.job?.status);
    if (detailsChanged) {
      game = await get(endpoint, signal);
      if (signal.aborted) return;
      updateDetails(game);
    }
    data = updated;
    serverOffset = updated.server_time * 1000 - Date.now();
    renderOverview();
  }

  async function mutate(body, success) {
    if (requestInProgress) return;
    requestInProgress = true;
    updateCountdown();
    show('正在处理…');
    try {
      const response = await fetch(endpoint + '/data', {
        method: 'POST', signal, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || '操作失败');
      if (signal.aborted) return;
      show(success(result));
      if (body.action === 'trash' || body.action === 'restore') {
        clearPreview();
        similarRevision++;
        similar.querySelector('ul').replaceChildren();
        similar.querySelector('[role="status"]').textContent = '';
        window.dispatchEvent(new Event('review-collection-changed'));
      }
      await refresh();
    } catch (error) {
      if (!signal.aborted) show(error.message, true);
    } finally {
      requestInProgress = false;
      updateCountdown();
    }
  }

  container.addEventListener('submit', async event => {
    event.preventDefault();
    const form = event.target;
    const values = Object.fromEntries(new FormData(form));
    const action = form.dataset.operation;
    if (action === 'backfill') {
      mutate({action, ...values}, () => '补采任务已加入队列');
    } else if (action === 'quota') {
      mutate({action, megabytes: Number(values.megabytes)}, result => `已将存储额度提高到 ${mb(result.quota_bytes)} MB`);
    } else if (action === 'preview') {
      clearPreview();
      pending?.abort();
      pending = new AbortController();
      const previewSignal = AbortSignal.any([signal, pending.signal]);
      show('正在查询…');
      try {
        const result = await get(endpoint + '/trash-preview?' + new URLSearchParams(values), previewSignal);
        if (previewSignal.aborted) return;
        const note = container.querySelector('#game-trash-preview-note');
        note.textContent = result.count ? `将移入 ${count(result.count)} 条评测，7 天内可恢复。` : '此日期范围内没有可移入的评测。';
        confirm.hidden = result.count === 0;
        trashPreview = result.count ? {...values, count: result.count} : null;
        preview.hidden = false;
        show('');
      } catch (error) {
        if (!previewSignal.aborted) show(error.message, true);
      }
    }
  }, {signal});
  container.addEventListener('input', event => {
    if (event.target.form?.dataset.operation === 'preview') {
      pending?.abort();
      clearPreview();
      if (!requestInProgress) show('');
    }
  }, {signal});
  container.addEventListener('click', event => {
    if (event.target === confirm && trashPreview) {
      mutate({action: 'trash', ...trashPreview}, result => `已将 ${count(result.review_count)} 条评测移入回收站`);
    } else if (event.target === resume) {
      mutate({action: 'resume-limited'}, () => '续采任务已加入队列');
    } else if (event.target.dataset.restore) {
      mutate({action: 'restore', batch: event.target.dataset.restore}, result => `已恢复 ${count(result.review_count)} 条评测`);
    }
  }, {signal});

  similarButton.addEventListener('click', async () => {
    const message = similar.querySelector('[role="status"]');
    const list = similar.querySelector('ul');
    const revision = similarRevision;
    similarButton.disabled = true;
    message.classList.remove('error');
    message.textContent = '正在比较评测关键词…';
    list.replaceChildren();
    try {
      const result = await get(endpoint + '/similar', signal);
      if (signal.aborted || revision !== similarRevision) return;
      message.textContent = result.items.length ? `依据最近 ${count(result.sample_reviews)} 条有效评测的关键词` :
        '本地评测样本不足或没有找到共享关键词的游戏。';
      list.innerHTML = result.items.map(item => `<li>
        <a href="${route('game/' + item.appid)}"><strong>${esc(item.name)}</strong></a>
        <span>${item.keywords.map(esc).join(' · ')}</span></li>`).join('');
    } catch (error) {
      if (!signal.aborted && revision === similarRevision) {
        message.classList.add('error');
        message.textContent = error.message;
      }
    } finally {
      similarButton.disabled = false;
    }
  }, {signal});

  const timer = window.setInterval(async () => {
    updateCountdown();
    if (!data?.trash.length && !ACTIVE_JOBS.has(data?.job?.status)) return;
    if (!requestInProgress) await refresh().catch(() => {});
  }, 5000);
  signal.addEventListener('abort', () => window.clearInterval(timer), {once: true});
  refresh().catch(error => { if (!signal.aborted) show(error.message, true); });
}
