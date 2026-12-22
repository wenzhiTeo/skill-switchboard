/* Skill Switchboard v3 Frontend — Zero Learning Curve 3-Agent Control */

let STATE = {
  sb: null,
  backups: { snapshots: [], bundles: [], restore_cli: '' },
  activeScope: 'global', // 'global' or repo.id
  showEmptyRepos: false,
  inboxCollapsed: false,
  expSelected: new Set(), // keys: `${workspace}||${norm}`
  view: { data: null, file: '' },
  diff: { data: null, left: '', right: '', file: '', fullContext: false },
};

// ─── Helpers & Language ───────────────────────────────────────────────

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

async function apiGet(url) {
  const r = await fetch(url);
  return r.json();
}

async function apiPost(url, payload) {
  const r = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload || {}),
  });
  return r.json();
}

function showToast(msg, kind = 'ok', snapshotId = null) {
  const c = document.getElementById('toast-container');
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  const undoHtml = snapshotId
    ? `<button class="btn btn-xs" style="background:rgba(255,255,255,.2);color:#fff" onclick="quickRollback('${esc(snapshotId)}')">${esc(t('btnUndo'))}</button>`
    : '';
  el.innerHTML = `<span>${esc(msg)}</span>${undoHtml}`;
  c.appendChild(el);
  setTimeout(() => el.remove(), 5500);
}

function relTime(ts) {
  if (!ts) return '-';
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (diff < 60) return t('timeJustNow');
  if (diff < 3600) return t('timeMinAgo', { n: Math.floor(diff / 60) });
  if (diff < 86400) return t('timeHrAgo', { n: Math.floor(diff / 3600) });
  const days = Math.floor(diff / 86400);
  if (days < 30) return t('timeDayAgo', { n: days });
  return t('timeMoAgo', { n: Math.floor(days / 30) });
}

function getToolMeta(tid) {
  return (STATE.sb?.all_tools || []).find(x => x.id === tid) || {
    id: tid, label: tid, short: tid.toUpperCase(), color: '#475569', bg: '#f1f5f9',
  };
}

function applyStaticText() {
  const lang = getLang();
  document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en';
  document.getElementById('lang-en')?.classList.toggle('active', lang === 'en');
  document.getElementById('lang-zh')?.classList.toggle('active', lang === 'zh');
  document.getElementById('brand-sub').textContent = t('brandSub');
  document.querySelectorAll('[data-i18n]').forEach(el => {
    el.textContent = t(el.dataset.i18n);
  });
  const s = document.getElementById('skill-search');
  if (s) s.placeholder = t('searchPh');
}

function setLang(lang) {
  localStorage.setItem('skillmgr_lang', lang === 'zh' ? 'zh' : 'en');
  applyStaticText();
  if (STATE.sb) renderAll();
}

// ─── Data Loading & Main Render ───────────────────────────────────────

async function refreshAll() {
  applyStaticText();
  const [sb, backups] = await Promise.all([apiGet('/api/switchboard'), apiGet('/api/backups')]);
  STATE.sb = sb;
  STATE.backups = backups;
  if (STATE.activeScope !== 'global' && !sb.repo_scopes.some(r => r.id === STATE.activeScope)) {
    STATE.activeScope = 'global';
  }
  renderAll();
}

function renderAll() {
  const sb = STATE.sb;
  const pendingCount = sb.pending_consolidate_count || 0;
  const btn = document.getElementById('btn-consolidate');
  const badge = document.getElementById('consolidate-badge');
  if (btn) {
    const lblSpan = btn.querySelector('[data-i18n]');
    if (pendingCount === 0) {
      btn.disabled = true;
      btn.className = 'btn btn-secondary';
      if (lblSpan) lblSpan.textContent = t('btnConsolidatedDone');
    } else {
      btn.disabled = false;
      btn.className = 'btn btn-primary';
      if (lblSpan) lblSpan.textContent = t('btnConsolidate');
    }
  }
  if (badge) {
    badge.textContent = pendingCount;
    badge.classList.toggle('hidden', pendingCount === 0);
  }

  renderFilterSelect();
  renderInbox();
  renderScopePills();
  renderMainBoard();
}

function renderFilterSelect() {
  const sel = document.getElementById('agent-filter');
  const prev = sel.value || 'all';
  const opts = [
    `<option value="all">${esc(t('filterAllAgents'))}</option>`,
    ...STATE.sb.tools.map(tl => `<option value="tool:${esc(tl.id)}">${esc(t('filterEnabledIn', { tool: tl.label }))}</option>`),
    `<option value="unconsolidated">${esc(t('filterUnconsolidated'))}</option>`,
  ];
  sel.innerHTML = opts.join('');
  if ([...sel.options].some(o => o.value === prev)) sel.value = prev;
}

// ─── 1. Plain-Language Action Inbox ───────────────────────────────────

function renderInbox() {
  const items = STATE.sb.inbox || [];
  const box = document.getElementById('inbox-section');
  if (!items.length) {
    box.classList.add('hidden');
    return;
  }
  box.classList.remove('hidden');
  const isZh = getLang() === 'zh';

  const sevBadge = (sev) => {
    const cls = sev === 'green' ? 'b-green' : sev === 'amber' ? 'b-amber' : sev === 'blue' ? 'b-blue' : 'b-gray';
    return `<span class="badge ${cls}">●</span>`;
  };

  const renderActBtn = (act, itemIdx) => {
    switch (act.type) {
      case 'diff_skill':
        return `<button class="btn btn-secondary btn-xs" onclick="openDiffModal('${esc(act.skill)}','${esc(act.left || '')}','${esc(act.right || '')}')">${esc(t('btnDiff'))}</button>`;
      case 'sync_global_latest':
        return `<button class="btn btn-primary btn-xs" onclick="inboxAlignGlobalLatest('${esc(act.skill)}', ${esc(JSON.stringify(act.tools))})">${esc(t('inboxActUpdateGlobal'))}</button>`;
      case 'adopt_wt_update':
        return `<button class="btn btn-primary btn-xs" onclick="inboxAdoptWt('${esc(act.repo)}','${esc(act.skill)}','${esc(act.source_ws)}')">${esc(t('inboxActAdoptWt'))}</button>`;
      case 'sync_repo_worktrees_shared':
        return `<button class="btn btn-primary btn-xs" onclick="syncRepoWorktrees('${esc(act.repo)}')">${esc(t('inboxActSyncWts'))}</button>`;
      case 'graduate_to_global':
        return `<button class="btn btn-primary btn-xs" onclick="graduateSkill('${esc(act.skill)}','${esc(act.source_ws)}','global',true)">${esc(t('inboxActPullGlobal'))}</button>`;
      case 'delete_batch':
        return `<button class="btn btn-primary btn-xs" onclick="inboxDeleteStale(${itemIdx})">${esc(t('inboxActCleanShadows'))}</button>`;
      case 'clean_ghosts':
        return `<button class="btn btn-secondary btn-xs" onclick="inboxCleanGhosts()">${esc(t('inboxActCleanGhosts'))}</button>`;
      default:
        return '';
    }
  };

  window._INBOX_ITEMS = items;

  const listHtml = STATE.inboxCollapsed ? '' : `<div class="inbox-list">${items.map((it, idx) => `
    <div class="inbox-item">
      <div>
        <div class="inbox-item-title">${sevBadge(it.severity)} <span>${esc(isZh && it.title_zh ? it.title_zh : it.title)}</span></div>
        <div class="inbox-item-sub">${esc(isZh && it.detail_zh ? it.detail_zh : it.detail)}</div>
      </div>
      <div class="inbox-item-actions">
        ${(it.actions || []).map(a => renderActBtn(a, idx)).join('')}
        <button class="btn btn-ghost btn-xs" onclick="dismissInbox('${esc(it.id)}')">${esc(t('btnDismiss'))}</button>
      </div>
    </div>
  `).join('')}</div>`;

  box.innerHTML = `
    <div class="inbox-head" onclick="STATE.inboxCollapsed=!STATE.inboxCollapsed;renderInbox()">
      <div class="inbox-head-title">🔔 <span>${esc(t('inboxTitle', { n: items.length }))}</span></div>
      <span class="btn btn-ghost btn-xs">${esc(STATE.inboxCollapsed ? t('inboxToggleShow') : t('inboxToggleHide'))}</span>
    </div>
    ${listHtml}
  `;
}

async function dismissInbox(id) {
  await apiPost('/api/inbox/dismiss', { id });
  await refreshAll();
}

async function inboxAlignGlobalLatest(skillNorm, outdatedTools) {
  for (const tid of outdatedTools) {
    const res = await runToggle({ scope: 'global', skill: skillNorm, tool: tid, enable: true });
    if (!res) return;
    if (res.error) { showToast(res.error, 'err'); return; }
  }
  showToast(t('toastToggledOn', { skill: skillNorm, tool: outdatedTools.join(', ') }));
  await refreshAll();
}

async function inboxAdoptWt(repoId, skillNorm, sourceWs) {
  const res = await apiPost('/api/hub/graduate', {
    skill: skillNorm, source_ws: sourceWs, target_scope: repoId, clean_local: false,
  });
  if (res.error) { showToast(res.error, 'err'); return; }
  showToast(t('toastGraduatedRepo', { skill: skillNorm, repo: repoId }), 'ok', res.snapshot_id);
  await refreshAll();
}

async function inboxDeleteStale(idx) {
  const it = window._INBOX_ITEMS?.[idx];
  const act = it?.actions?.find(a => a.type === 'delete_batch');
  if (!act) return;
  const payload = { items: act.items, dry_run: true, label: 'Clean stale repo copies overriding Global' };
  const preview = await apiPost('/api/sync/delete-batch', payload);
  openPreviewModal(
    getLang() === 'zh' ? it.title_zh : it.title,
    getLang() === 'zh' ? it.detail_zh : it.detail,
    preview,
    async () => {
      const exec = await apiPost('/api/sync/delete-batch', { ...payload, dry_run: false });
      showToast(`${t('inboxActCleanShadows')} (${exec.actionable_count})`, 'ok', exec.snapshot_id);
      await refreshAll();
    },
  );
}

async function inboxCleanGhosts() {
  const preview = await apiPost('/api/sync/clean-ghosts', { dry_run: true });
  openPreviewModal(t('inboxActCleanGhosts'), '', preview, async () => {
    const exec = await apiPost('/api/sync/clean-ghosts', { dry_run: false });
    showToast(`${t('inboxActCleanGhosts')} (${exec.actionable_count})`, 'ok', exec.snapshot_id);
    await refreshAll();
  });
}

// ─── 2. Scope Switcher Pills ──────────────────────────────────────────

function setScope(scopeId) {
  STATE.activeScope = scopeId;
  STATE.expSelected.clear();
  renderScopePills();
  renderMainBoard();
}

function renderScopePills() {
  const { global_scope, repo_scopes } = STATE.sb;
  const nonEmptyRepos = repo_scopes.filter(r => r.shared_count + r.experimental_count > 0);
  const emptyRepos = repo_scopes.filter(r => r.shared_count + r.experimental_count === 0);

  const visibleRepos = STATE.showEmptyRepos ? repo_scopes : nonEmptyRepos;
  // Ensure activeScope stays visible even if empty
  if (!STATE.showEmptyRepos && STATE.activeScope !== 'global' && !visibleRepos.some(r => r.id === STATE.activeScope)) {
    const cur = repo_scopes.find(r => r.id === STATE.activeScope);
    if (cur) visibleRepos.push(cur);
  }

  let html = `<button class="scope-pill ${STATE.activeScope === 'global' ? 'active' : ''}" onclick="setScope('global')">
    <span>🌍 Global</span>
    <span class="pill-cnt">${global_scope.skill_count}</span>
  </button>`;

  for (const r of visibleRepos) {
    const cntTxt = r.experimental_count > 0 ? `${r.shared_count} + ${r.experimental_count} exp` : `${r.shared_count}`;
    html += `<button class="scope-pill ${STATE.activeScope === r.id ? 'active' : ''}" onclick="setScope('${esc(r.id)}')">
      <span>📁 ${esc(r.label)}</span>
      <span class="pill-cnt">${esc(cntTxt)}</span>
    </button>`;
  }

  if (emptyRepos.length > 0) {
    html += `<button class="btn btn-ghost btn-sm" style="border-radius:99px" onclick="STATE.showEmptyRepos=!STATE.showEmptyRepos;renderScopePills()">
      ${esc(STATE.showEmptyRepos ? t('scopeEmptyHide') : t('scopeEmptyToggle', { n: emptyRepos.length }))}
    </button>`;
  }

  document.getElementById('scope-pills').innerHTML = html;
}

// ─── 3. Main 3-Agent Switchboard ──────────────────────────────────────

function _filterRows(rows) {
  const q = (document.getElementById('skill-search')?.value || '').trim().toLowerCase();
  const af = document.getElementById('agent-filter')?.value || 'all';
  return rows.filter(r => {
    if (q && !r.norm.includes(q) && !(r.description || '').toLowerCase().includes(q)) return false;
    if (af.startsWith('tool:')) {
      const tid = af.slice(5);
      return r.agents?.[tid]?.state === 'on' || r.agents?.[tid]?.state === 'outdated';
    }
    if (af === 'unconsolidated') {
      return !r.in_hub && !r.is_git_tracked;
    }
    return true;
  });
}

function _renderSwitchCell(scopeId, skillNorm, tool, cell) {
  const state = cell?.state || 'off';
  if (state === 'on') {
    const isJson = cell.via === 'manifest';
    const mainLbl = isJson ? t('swMounted') : t('swEnabled');
    const subMap = { hub_link: t('swSubHub'), manifest: t('swSubJson'), local: t('swSubLocal'), symlink: t('swSubLink'), git: t('swSubGit') };
    const wtWarn = cell.missing_wt_count ? ` · ${t('swSubMissingWt', { n: cell.missing_wt_count })}` : '';
    const sub = (subMap[cell.via] || '') + wtWarn;
    return `<button class="sw-btn on" onclick="toggleSkill('${esc(scopeId)}','${esc(skillNorm)}','${esc(tool.id)}',false)" title="${esc(cell.path || '')}">
      <span class="default-lbl">${esc(mainLbl)} <span class="sw-sub">${esc(sub)}</span></span>
      <span class="hover-lbl">${esc(t('swDisableHover'))}</span>
    </button>`;
  }
  if (state === 'outdated') {
    return `<button class="sw-btn outdated" onclick="toggleSkill('${esc(scopeId)}','${esc(skillNorm)}','${esc(tool.id)}',true)" title="md5:${esc(cell.md5 || '')} (${esc(cell.mtime_iso || '')})">
      <span>${esc(t('swUpdate'))}</span>
    </button>`;
  }
  return `<button class="sw-btn off" onclick="toggleSkill('${esc(scopeId)}','${esc(skillNorm)}','${esc(tool.id)}',true)">
    <span>${esc(t('swEnable'))}</span>
  </button>`;
}

function renderMainBoard() {
  const sb = STATE.sb;
  const tools = sb.tools;
  const container = document.getElementById('board-section');

  if (STATE.activeScope === 'global') {
    const g = sb.global_scope;
    const rows = _filterRows(g.skills);
    const unconsolidatedBtn = g.unconsolidated_count > 0
      ? `<button class="btn btn-primary btn-sm" onclick="openConsolidateModal('global')">${esc(t('btnConsolidateGlobal', { n: g.unconsolidated_count }))}</button>`
      : '';

    container.innerHTML = `
      <div class="card">
        <div class="card-header">
          <div class="card-title-wrap">
            <span class="card-title">🌍 ${esc(t('globalBannerTitle'))}</span>
            <span class="badge b-blue">${g.skill_count}</span>
          </div>
          <div>${unconsolidatedBtn}</div>
        </div>
        <div class="card-sub-bar">
          <span>${esc(t('globalBannerDesc', { hub: sb.hub_dir }))}</span>
        </div>
        <div class="sb-table-wrap">
          <table class="sb-table">
            <thead>
              <tr>
                <th>${esc(t('colSkill'))}</th>
                ${tools.map(tl => `<th class="agent-col"><span style="color:${tl.color}">●</span> ${esc(tl.label)}</th>`).join('')}
                <th style="text-align:right">${esc(t('colActions'))}</th>
              </tr>
            </thead>
            <tbody>
              ${rows.length ? rows.map(r => _renderSkillRowHtml('global', r, tools)).join('')
                : `<tr><td colspan="${tools.length + 2}" class="empty-state">${esc(t('emptySkills'))}</td></tr>`}
            </tbody>
          </table>
        </div>
      </div>
    `;
    return;
  }

  // Repo Scope View
  const rscope = sb.repo_scopes.find(r => r.id === STATE.activeScope);
  if (!rscope) return;
  const sharedRows = _filterRows(rscope.shared_skills);

  const wtsBarHtml = rscope.worktrees.length > 0 ? `
    <div class="card-sub-bar">
      <div class="wt-chip-list">
        <strong>${esc(t('lblWorktrees'))}</strong>
        <span class="wt-chip"><strong>${esc(rscope.main_id)}</strong> <span class="mono" style="color:var(--muted)">[${esc(rscope.main_branch || 'main')}]</span></span>
        ${rscope.worktrees.map(w => `<span class="wt-chip">${esc(w.label)} <span class="mono" style="color:var(--muted)">[${esc(w.branch || '-')}]</span></span>`).join('')}
      </div>
      ${rscope.worktrees_missing_shared > 0
        ? `<button class="btn btn-primary btn-xs" onclick="syncRepoWorktrees('${esc(rscope.id)}')">${esc(t('btnSyncWorktreesNow'))}</button>`
        : ''}
    </div>
  ` : '';

  const bannerNote = rscope.is_git_tracked
    ? t('repoBannerGitTracked')
    : t('repoBannerDesc', { n: rscope.worktrees.length });

  let html = `
    <div class="card">
      <div class="card-header">
        <div class="card-title-wrap">
          <span class="card-title">📁 ${esc(t('repoBannerTitle', { repo: rscope.label }))}</span>
          <span class="badge b-blue">${rscope.shared_count}</span>
          ${rscope.is_git_tracked ? `<span class="badge b-gray">${esc(t('badgeGit'))}</span>` : ''}
        </div>
        <div style="font-size:12px;color:var(--muted)">${esc(bannerNote)}</div>
      </div>
      ${wtsBarHtml}
      <div class="sb-table-wrap">
        <table class="sb-table">
          <thead>
            <tr>
              <th>${esc(t('colSkill'))}</th>
              ${tools.map(tl => `<th class="agent-col"><span style="color:${tl.color}">●</span> ${esc(tl.label)}</th>`).join('')}
              <th style="text-align:right">${esc(t('colActions'))}</th>
            </tr>
          </thead>
          <tbody>
            ${sharedRows.length ? sharedRows.map(r => _renderSkillRowHtml(rscope.id, r, tools)).join('')
              : `<tr><td colspan="${tools.length + 2}" class="empty-state">${esc(t('emptySkills'))}</td></tr>`}
          </tbody>
        </table>
      </div>
    </div>
  `;

  // Experimental Worktree-Only Skills Card (with Multi-Select & Batch Actions!)
  const allExp = rscope.experimental_skills || [];
  const validExpKeys = new Set(allExp.map(e => `${e.workspace}||${e.norm}`));
  STATE.expSelected = new Set([...STATE.expSelected].filter(k => validExpKeys.has(k)));

  const q = (document.getElementById('skill-search')?.value || '').trim().toLowerCase();
  const expRows = allExp.filter(e =>
    !q || e.norm.includes(q) || (e.description || '').toLowerCase().includes(q) || e.workspace_label.toLowerCase().includes(q)
  );
  if (expRows.length > 0) {
    const selCount = STATE.expSelected.size;
    const allVisibleSelected = expRows.every(e => STATE.expSelected.has(`${e.workspace}||${e.norm}`));

    // Group counts per worktree for 1-click worktree selection chips
    const wtCounts = new Map();
    for (const e of expRows) {
      const prev = wtCounts.get(e.workspace) || { id: e.workspace, label: e.workspace_label, count: 0 };
      prev.count += 1;
      wtCounts.set(e.workspace, prev);
    }
    const wtSelectBar = wtCounts.size > 1 ? `
      <div class="card-sub-bar">
        <div class="wt-chip-list">
          <span>${esc(t('expQuickSelectLbl'))}</span>
          ${[...wtCounts.values()].map(w =>
            `<button class="btn btn-secondary btn-xs" onclick="expToggleWorktree('${esc(w.id)}')">${esc(w.label)} (${w.count})</button>`
          ).join('')}
          ${selCount > 0 ? `<button class="btn btn-ghost btn-xs" onclick="expClearSelection()">${esc(t('expClearSel'))}</button>` : ''}
        </div>
      </div>
    ` : '';

    html += `
      <div class="card">
        <div class="card-header">
          <div>
            <div class="card-title">${esc(t('expCardTitle', { n: expRows.length }))}</div>
            <div style="font-size:12px;color:var(--muted);margin-top:2px">${esc(t('expCardSub'))}</div>
          </div>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
            <span class="badge b-blue">${esc(t('expSelectedBadge', { n: selCount }))}</span>
            <button class="btn btn-primary btn-xs" ${selCount ? '' : 'disabled'} onclick="batchGraduateExp('${esc(rscope.id)}')">${esc(t('btnBatchGradRepo', { n: selCount }))}</button>
            <button class="btn btn-secondary btn-xs" ${selCount ? '' : 'disabled'} onclick="batchGraduateExp('global')">${esc(t('btnBatchGradGlobal', { n: selCount }))}</button>
            <button class="btn btn-danger btn-xs" ${selCount ? '' : 'disabled'} onclick="batchDeleteExp()">${esc(t('btnBatchDelete', { n: selCount }))}</button>
          </div>
        </div>
        ${wtSelectBar}
        <div class="sb-table-wrap">
          <table class="sb-table">
            <thead>
              <tr>
                <th style="width:36px"><input type="checkbox" ${allVisibleSelected ? 'checked' : ''} onchange="expToggleAllVisible(this.checked)"></th>
                <th>${esc(t('colSkill'))}</th>
                <th>${esc(t('colWorktree'))}</th>
                <th>${esc(t('colAgentsPresent'))}</th>
                <th>${esc(t('colUpdated'))}</th>
                <th style="text-align:right">${esc(t('colActions'))}</th>
              </tr>
            </thead>
            <tbody>
              ${expRows.map(e => {
                const rowKey = `${e.workspace}||${e.norm}`;
                const isChecked = STATE.expSelected.has(rowKey);
                const firstTool = e.tools[0]?.tool || 'codebuddy';
                const toolBadges = e.tools.map(te => {
                  const tm = getToolMeta(te.tool);
                  return `<span class="badge" style="background:${tm.bg};color:${tm.color}">${esc(tm.label)}${te.is_symlink ? ' ⛓' : ''}</span>`;
                }).join(' ');
                const gBadge = e.global_rel === 'same_as_global' ? `<span class="badge b-gray">${esc(t('badgeSameGlobal'))}</span>`
                  : e.global_rel === 'older_than_global' ? `<span class="badge b-amber">${esc(t('badgeOlderGlobal'))}</span>`
                  : e.global_rel === 'newer_than_global' ? `<span class="badge b-green">${esc(t('badgeNewerGlobal'))}</span>` : '';
                return `<tr>
                  <td><input type="checkbox" ${isChecked ? 'checked' : ''} onchange="expToggleOne('${esc(rowKey)}', this.checked)"></td>
                  <td>
                    <div class="skill-title-row">
                      <button class="skill-link-btn" onclick="openViewModal('${esc(e.norm)}','${esc(e.workspace)}','${esc(firstTool)}')">${esc(e.norm)}</button>
                      ${gBadge}
                    </div>
                    <div class="skill-desc" title="${esc(e.description || '')}">${esc(e.description || '—')}</div>
                  </td>
                  <td>
                    <strong>${esc(e.workspace_label)}</strong>
                    ${e.branch ? `<span class="badge b-gray mono">[${esc(e.branch)}]</span>` : ''}
                  </td>
                  <td>${toolBadges}</td>
                  <td>
                    <div>${esc(relTime(e.mtime))}</div>
                    <div class="skill-meta">${esc(e.mtime_iso)} · ${e.files_count}f/${e.lines}L</div>
                  </td>
                  <td style="text-align:right;white-space:nowrap">
                    <button class="btn btn-ghost btn-xs" onclick="openViewModal('${esc(e.norm)}','${esc(e.workspace)}','${esc(firstTool)}')">${esc(t('btnView'))}</button>
                    <button class="btn btn-primary btn-xs" onclick="graduateSkill('${esc(e.norm)}','${esc(e.workspace)}','${esc(rscope.id)}',false)">${esc(t('btnGraduateRepo'))}</button>
                    <button class="btn btn-secondary btn-xs" onclick="graduateSkill('${esc(e.norm)}','${esc(e.workspace)}','global',true)">${esc(t('btnGraduateGlobal'))}</button>
                    <button class="btn btn-danger btn-xs" onclick="deleteExperimental('${esc(e.norm)}','${esc(e.workspace)}',${esc(JSON.stringify(e.tools.map(x => x.tool)))})">${esc(t('btnDelete'))}</button>
                  </td>
                </tr>`;
              }).join('')}
            </tbody>
          </table>
        </div>
      </div>
    `;
  }

  container.innerHTML = html;
}

function _renderSkillRowHtml(scopeId, row, tools) {
  const hubBadge = row.in_hub
    ? `<span class="badge b-green">${esc(t('badgeHub'))}</span>`
    : row.is_git_tracked
      ? `<span class="badge b-gray">${esc(t('badgeGit'))}</span>`
      : `<span class="badge b-gray">${esc(t('badgeUnconsolidated'))}</span>`;

  const globalShadowBadge = row.global_rel === 'same_as_global' ? `<span class="badge b-gray">${esc(t('badgeSameGlobal'))}</span>`
    : row.global_rel === 'older_than_global' ? `<span class="badge b-amber">${esc(t('badgeOlderGlobal'))}</span>`
    : row.global_rel === 'newer_than_global' ? `<span class="badge b-green">${esc(t('badgeNewerGlobal'))}</span>` : '';

  const hasDiff = Object.values(row.agents).some(c => c.state === 'outdated') || row.global_rel === 'older_than_global' || row.global_rel === 'newer_than_global';

  return `<tr>
    <td>
      <div class="skill-title-row">
        <button class="skill-link-btn" onclick="openViewModal('${esc(row.norm)}')">${esc(row.norm)}</button>
        ${hubBadge}
        ${globalShadowBadge}
      </div>
      <div class="skill-desc" title="${esc(row.description || '')}">${esc(row.description || '—')}</div>
      <div class="skill-meta">${esc(relTime(row.latest_mtime))} (${esc(row.latest_mtime_iso || '-')}) · ${row.files_count} files · ${row.lines} lines</div>
    </td>
    ${tools.map(tl => `<td class="agent-col">${_renderSwitchCell(scopeId, row.norm, tl, row.agents[tl.id])}</td>`).join('')}
    <td style="text-align:right;white-space:nowrap">
      <button class="btn btn-ghost btn-xs" onclick="openViewModal('${esc(row.norm)}')">${esc(t('btnView'))}</button>
      ${hasDiff ? `<button class="btn btn-secondary btn-xs" onclick="openDiffModal('${esc(row.norm)}')">${esc(t('btnDiff'))}</button>` : ''}
      ${scopeId !== 'global' ? `<button class="btn btn-secondary btn-xs" onclick="graduateSkill('${esc(row.norm)}','${esc(STATE.sb.repo_scopes.find(x => x.id === scopeId)?.main_id || scopeId)}','global',true)">${esc(t('btnPromoteGlobal'))}</button>` : ''}
      <button class="btn btn-danger btn-xs" onclick="deleteScopeSkill('${esc(scopeId)}','${esc(row.norm)}')">${esc(t('btnDelete'))}</button>
    </td>
  </tr>`;
}

// ─── Switchboard Direct Actions ───────────────────────────────────────

// ─── Version conflicts ────────────────────────────────────────────────
// The server never guesses which of several differing copies is right (git checkout / clone reset
// modification times), so when copies differ it returns a `conflict` and the user picks one here.

function _variantLocationLabel(loc) {
  if (loc === 'hub') return 'Hub';
  const i = loc.lastIndexOf(':');
  return i < 0 ? loc : `${loc.slice(0, i)} · ${getToolMeta(loc.slice(i + 1)).label}`;
}

// Default pick: the Hub copy (what the user settled on before), else the newest.
function _defaultVariantPath(variants) {
  return (variants.find(v => v.locations.includes('hub')) || variants[0]).path;
}

function _renderVariantOptions(name, variants, checkedPath) {
  return variants.map((v, idx) => `<label class="variant-opt">
      <input type="radio" name="${esc(name)}" value="${esc(v.path)}" ${v.path === checkedPath ? 'checked' : ''}>
      <div>
        <div><strong>${esc(v.locations.map(_variantLocationLabel).join(', '))}</strong>
          ${idx === 0 ? `<span class="badge b-gray">${esc(t('conflictNewestHint'))}</span>` : ''}</div>
        <div class="skill-meta mono">${esc(v.mtime_iso)} · md5 ${esc(v.md5.slice(0, 8))} · ${esc(v.path)}</div>
      </div>
    </label>`).join('');
}

// Resolves to the chosen variant's path, or null if the user cancels (button, ×, or click outside).
function pickVariant(conflict) {
  return new Promise(resolve => {
    const modal = document.getElementById('action-modal');
    let done = false;
    let observer = null;
    const finish = val => {
      if (done) return;
      done = true;
      observer?.disconnect();
      closeModal('action-modal');
      resolve(val);
    };
    document.getElementById('action-modal-title').textContent = t('conflictTitle');
    document.getElementById('action-modal-sub').textContent = t('conflictSub', { skill: conflict.skill, n: conflict.variants.length });
    document.getElementById('action-modal-body').innerHTML =
      `<div class="variant-list">${_renderVariantOptions('variant-pick', conflict.variants, _defaultVariantPath(conflict.variants))}</div>`;
    document.getElementById('action-modal-footer').innerHTML = `
      <button class="btn btn-ghost" id="variant-diff-btn">${esc(t('btnDiff'))}</button>
      <div style="display:flex;gap:8px">
        <button class="btn btn-secondary" id="variant-cancel-btn">${esc(t('btnCancel'))}</button>
        <button class="btn btn-primary" id="variant-keep-btn">${esc(t('conflictKeepBtn'))}</button>
      </div>`;
    document.getElementById('variant-diff-btn').onclick = () => openDiffModal(conflict.skill);
    document.getElementById('variant-cancel-btn').onclick = () => finish(null);
    document.getElementById('variant-keep-btn').onclick = () =>
      finish(document.querySelector('input[name="variant-pick"]:checked')?.value || null);
    modal.classList.add('show');
    observer = new MutationObserver(() => { if (!modal.classList.contains('show')) finish(null); });
    observer.observe(modal, { attributes: true, attributeFilter: ['class'] });
  });
}

// POST a toggle; if the copies involved differ, ask which version to keep and retry with it.
// Resolves to the server result, or null if the user cancelled the choice.
async function runToggle(payload) {
  const res = await apiPost('/api/hub/toggle', payload);
  if (!res.conflict) return res;
  const picked = await pickVariant(res.conflict);
  if (!picked) return null;
  return apiPost('/api/hub/toggle', { ...payload, source_path: picked });
}

async function toggleSkill(scope, skill, toolId, enable) {
  const res = await runToggle({ scope, skill, tool: toolId, enable });
  if (!res) return;
  if (res.error) { showToast(res.error, 'err'); return; }
  const toolName = getToolMeta(toolId).label;
  showToast(
    enable ? t('toastToggledOn', { skill, tool: toolName }) : t('toastToggledOff', { skill, tool: toolName }),
    'ok',
    res.snapshot_id,
  );
  await refreshAll();
}

function keptCopiesNote(res) {
  const kept = res.kept_copies || [];
  return kept.length ? ' ' + t('noteKeptCopies', { list: kept.join(', ') }) : '';
}

async function graduateSkill(skill, sourceWs, targetScope, cleanLocal) {
  if (targetScope === 'global' && !confirm(t('confirmPromoteGlobal', { skill }))) return;
  const res = await apiPost('/api/hub/graduate', {
    skill, source_ws: sourceWs, target_scope: targetScope, clean_local: cleanLocal,
  });
  if (res.error) { showToast(res.error, 'err'); return; }
  showToast(
    targetScope === 'global'
      ? t('toastGraduatedGlobal', { skill }) + keptCopiesNote(res)
      : t('toastGraduatedRepo', { skill, repo: targetScope }),
    'ok',
    res.snapshot_id,
  );
  await refreshAll();
}

async function syncRepoWorktrees(repoId) {
  const res = await apiPost('/api/hub/sync-worktrees', { repo: repoId });
  if (res.error) { showToast(res.error, 'err'); return; }
  await refreshAll();
  if (res.conflict_count) {
    // Skills whose copies differ were left alone; let the user choose a version for each.
    await openConsolidateModal(repoId);
    return;
  }
  showToast(t('toastSyncedWts', { repo: repoId }));
}

async function deleteScopeSkill(scope, skill) {
  if (!confirm(t('confirmDeleteSkill', { skill, scope }))) return;
  const res = await apiPost('/api/hub/delete-skill', { scope, skill });
  if (res.error) { showToast(res.error, 'err'); return; }
  showToast(t('toastDeletedSkill', { skill, scope }), 'ok', res.snapshot_id);
  await refreshAll();
}

async function deleteExperimental(skill, wsId, toolIds) {
  if (!confirm(t('confirmDeleteSkill', { skill, scope: wsId }))) return;
  const items = toolIds.map(tid => ({ skill, workspace: wsId, tool: tid }));
  const res = await apiPost('/api/sync/delete-batch', { items, dry_run: false, label: `Delete experimental ${skill} in ${wsId}` });
  if (res.error) { showToast(res.error, 'err'); return; }
  showToast(t('toastDeletedSkill', { skill, scope: wsId }), 'ok', res.snapshot_id);
  await refreshAll();
}

// ── Multi-Select Helpers & Batch Actions for Experimental Skills ──────

function _currentVisibleExpRows() {
  const rscope = STATE.sb?.repo_scopes?.find(r => r.id === STATE.activeScope);
  if (!rscope) return [];
  const q = (document.getElementById('skill-search')?.value || '').trim().toLowerCase();
  return (rscope.experimental_skills || []).filter(e =>
    !q || e.norm.includes(q) || (e.description || '').toLowerCase().includes(q) || e.workspace_label.toLowerCase().includes(q)
  );
}

function expToggleOne(key, checked) {
  if (checked) STATE.expSelected.add(key);
  else STATE.expSelected.delete(key);
  renderMainBoard();
}

function expToggleAllVisible(checked) {
  for (const e of _currentVisibleExpRows()) {
    const k = `${e.workspace}||${e.norm}`;
    if (checked) STATE.expSelected.add(k);
    else STATE.expSelected.delete(k);
  }
  renderMainBoard();
}

function expToggleWorktree(wsId) {
  const rows = _currentVisibleExpRows().filter(e => e.workspace === wsId);
  const allChecked = rows.length > 0 && rows.every(e => STATE.expSelected.has(`${e.workspace}||${e.norm}`));
  for (const e of rows) {
    const k = `${e.workspace}||${e.norm}`;
    if (allChecked) STATE.expSelected.delete(k);
    else STATE.expSelected.add(k);
  }
  renderMainBoard();
}

function expClearSelection() {
  STATE.expSelected.clear();
  renderMainBoard();
}

async function batchGraduateExp(targetScope) {
  const keys = [...STATE.expSelected];
  if (!keys.length) return;
  if (targetScope === 'global' && !confirm(t('confirmBatchGradGlobal', { n: keys.length }))) return;
  const items = keys.map(k => {
    const [source_ws, skill] = k.split('||');
    return { skill, source_ws };
  });
  const res = await apiPost('/api/hub/graduate-batch', {
    items,
    target_scope: targetScope,
    clean_local: targetScope === 'global',
  });
  if (res.error) { showToast(res.error, 'err'); return; }
  STATE.expSelected.clear();
  showToast(
    targetScope === 'global'
      ? t('toastBatchGradGlobal', { n: res.count }) + keptCopiesNote(res)
      : t('toastBatchGradRepo', { n: res.count, repo: targetScope }),
    'ok',
    res.snapshot_id,
  );
  await refreshAll();
}

async function batchDeleteExp() {
  const rscope = STATE.sb?.repo_scopes?.find(r => r.id === STATE.activeScope);
  if (!rscope || !STATE.expSelected.size) return;
  const selKeys = [...STATE.expSelected];
  if (!confirm(t('confirmBatchDeleteExp', { n: selKeys.length }))) return;

  const items = [];
  for (const k of selKeys) {
    const [wsId, norm] = k.split('||');
    const row = (rscope.experimental_skills || []).find(e => e.workspace === wsId && e.norm === norm);
    if (!row) continue;
    for (const te of row.tools) {
      items.push({ skill: norm, workspace: wsId, tool: te.tool });
    }
  }
  const res = await apiPost('/api/sync/delete-batch', {
    items,
    dry_run: false,
    label: `Batch delete ${selKeys.length} experimental skill(s) in ${rscope.id}`,
  });
  if (res.error) { showToast(res.error, 'err'); return; }
  STATE.expSelected.clear();
  showToast(t('toastBatchDeletedExp', { n: selKeys.length }), 'ok', res.snapshot_id);
  await refreshAll();
}

async function quickRollback(snapId) {
  const res = await apiPost('/api/backups/rollback', { snapshot_id: snapId });
  if (res.error) { showToast(res.error, 'err'); return; }
  showToast(t('toastRolledBack', { n: res.restored.length }));
  await refreshAll();
}

// ─── Consolidate to Hub Modal ─────────────────────────────────────────

async function openConsolidateModal(scope = 'all') {
  const preview = await apiPost('/api/hub/consolidate', { scope, dry_run: true });
  document.getElementById('action-modal-title').textContent = t('consolidateTitle');
  document.getElementById('action-modal-sub').textContent = t('consolidateSub');

  const ops = preview.results || [];
  if (!ops.length) {
    document.getElementById('action-modal-body').innerHTML = `<div class="empty-state">${esc(t('consolidateAlreadyClean'))}</div>`;
    document.getElementById('action-modal-footer').innerHTML = `<span></span><button class="btn btn-secondary" onclick="closeModal('action-modal')">${esc(t('btnClose'))}</button>`;
    document.getElementById('action-modal').classList.add('show');
    return;
  }

  const conflicts = ops.filter(o => o.action === 'conflict');
  const plainOps = ops.filter(o => o.action !== 'conflict');
  const conflictHtml = conflicts.length
    ? `<div class="conflict-block">
        <div class="conflict-head">${esc(t('consolidateConflictsHead', { n: conflicts.length }))}</div>
        ${conflicts.map((c, i) => `<div class="conflict-item">
          <div class="conflict-skill">
            <strong class="mono">${esc(c.skill)}</strong>
            <span class="badge b-gray">${esc(c.scope)}</span>
            <button class="btn btn-ghost btn-xs" onclick="openDiffModal('${esc(c.skill)}')">${esc(t('btnDiff'))}</button>
          </div>
          <div class="variant-list">${_renderVariantOptions(`cf-${i}`, c.variants, _defaultVariantPath(c.variants))}</div>
        </div>`).join('')}
      </div>`
    : '';
  document.getElementById('action-modal-body').innerHTML =
    conflictHtml + (plainOps.length || !conflicts.length ? _renderOpsTable(plainOps) : '');
  document.getElementById('action-modal-footer').innerHTML = `
    <span style="font-size:12px;color:var(--muted)">${esc(t('modalDryRunFoot'))}</span>
    <div style="display:flex;gap:8px">
      <button class="btn btn-secondary" onclick="closeModal('action-modal')">${esc(t('btnCancel'))}</button>
      <button class="btn btn-primary" id="consolidate-go-btn">${esc(t('btnConfirmConsolidate', { n: ops.length }))}</button>
    </div>
  `;
  document.getElementById('consolidate-go-btn').onclick = async (ev) => {
    const choices = {};
    conflicts.forEach((c, i) => {
      const picked = document.querySelector(`input[name="cf-${i}"]:checked`);
      if (picked) choices[c.choice_key] = picked.value;
    });
    ev.target.disabled = true;
    ev.target.textContent = t('btnApplying');
    const exec = await apiPost('/api/hub/consolidate', { scope, dry_run: false, choices });
    closeModal('action-modal');
    if (exec.error) { showToast(exec.error, 'err'); return; }
    showToast(t('toastConsolidated', { id: exec.backup_bundle_id || '' }));
    await refreshAll();
  };
  document.getElementById('action-modal').classList.add('show');
}

function _renderOpsTable(ops) {
  if (!ops.length) return `<div class="empty-state">${esc(t('opsAllClean'))}</div>`;
  return `<table class="ops-table">
    <thead><tr><th>Action</th><th>Skill</th><th>Target</th></tr></thead>
    <tbody>
      ${ops.map(o => `<tr>
        <td><span class="badge b-blue">${esc(o.action)}</span></td>
        <td class="mono"><strong>${esc(o.skill || '')}</strong></td>
        <td>
          <div class="mono" style="font-size:11px;word-break:break-all">${esc(o.target_path || '')}</div>
          <div style="font-size:11px;color:var(--muted)">${esc(o.reason || '')}</div>
        </td>
      </tr>`).join('')}
    </tbody>
  </table>`;
}

function openPreviewModal(title, sub, previewRes, onConfirm) {
  document.getElementById('action-modal-title').textContent = title;
  document.getElementById('action-modal-sub').textContent = sub || '';
  const ops = (previewRes.results || []).filter(o => o.action !== 'skip');
  document.getElementById('action-modal-body').innerHTML = _renderOpsTable(ops);
  document.getElementById('action-modal-footer').innerHTML = `
    <span style="font-size:12px;color:var(--muted)">${esc(t('modalDryRunFoot'))}</span>
    <div style="display:flex;gap:8px">
      <button class="btn btn-secondary" onclick="closeModal('action-modal')">${esc(t('btnCancel'))}</button>
      <button class="btn btn-primary" id="preview-confirm-btn" ${ops.length ? '' : 'disabled'}>${esc(t('btnConfirmApply', { n: ops.length }))}</button>
    </div>
  `;
  if (ops.length) {
    document.getElementById('preview-confirm-btn').onclick = async (ev) => {
      ev.target.disabled = true;
      ev.target.textContent = t('btnApplying');
      await onConfirm();
      closeModal('action-modal');
    };
  }
  document.getElementById('action-modal').classList.add('show');
}

// ─── Escape-Hatch Modal: Materialize (Detach) + Full Backup Bundles ───

function openRecoverModal() {
  document.getElementById('recover-modal-title').textContent = t('recoverTitle');
  document.getElementById('recover-modal-sub').textContent = t('recoverSub');
  renderRecoverModalBody('all');
  document.getElementById('recover-modal').classList.add('show');
}

function renderRecoverModalBody(selectedTarget = 'all') {
  const { repo_scopes } = STATE.sb;
  const { bundles, snapshots, restore_cli } = STATE.backups;

  const targetOpts = [
    `<option value="all" ${selectedTarget === 'all' ? 'selected' : ''}>${esc(t('optTargetAll'))}</option>`,
    `<option value="global" ${selectedTarget === 'global' ? 'selected' : ''}>${esc(t('optTargetGlobal'))}</option>`,
    ...repo_scopes.map(r => `<option value="${esc(r.id)}" ${selectedTarget === r.id ? 'selected' : ''}>${esc(t('optTargetRepo', { name: r.label }))}</option>`),
  ].join('');

  const cliCmd = `python3 "${restore_cli}" materialize --target ${selectedTarget} --apply`;

  const bundlesHtml = bundles.length ? bundles.map(b => `
    <div class="list-item">
      <div>
        <div style="font-weight:700">${esc(b.label)} <span class="badge b-gray">${b.item_count} items</span></div>
        <div class="skill-meta">${esc(b.created_at)} · ${esc(b.id)}</div>
        <div class="mono" style="font-size:10.5px;color:var(--muted);margin-top:2px">python3 "${esc(b.restore_script)}" --target ${esc(selectedTarget)} --apply</div>
      </div>
      <button class="btn btn-secondary btn-xs" onclick="restoreBundleUI('${esc(b.id)}')">${esc(t('btnRestoreBundle'))}</button>
    </div>
  `).join('') : `<div class="empty-state" style="padding:14px">${esc(t('emptyBundles'))}</div>`;

  const snapsHtml = snapshots.slice(0, 12).length ? snapshots.slice(0, 12).map(s => `
    <div class="list-item">
      <div>
        <div style="font-weight:600;font-size:12.5px">${esc(s.label)}</div>
        <div class="skill-meta">${esc(s.created_at)} · ${s.item_count} items</div>
      </div>
      <button class="btn btn-ghost btn-xs" onclick="confirmRollbackUI('${esc(s.id)}')">${esc(t('btnRollback'))}</button>
    </div>
  `).join('') : `<div class="empty-state" style="padding:14px">${esc(t('emptySnapshots'))}</div>`;

  document.getElementById('recover-modal-body').innerHTML = `
    <div class="sub-box">
      <h3>${esc(t('matBoxTitle'))}</h3>
      <p>${esc(t('matBoxDesc'))}</p>
      <div class="form-row">
        <div class="field">
          <label>${esc(t('lblTargetScope'))}</label>
          <select id="rec-target-sel" onchange="renderRecoverModalBody(this.value)">${targetOpts}</select>
        </div>
      </div>
      <div style="font-size:11.5px;color:var(--muted)">${esc(t('cliHintLabel'))}</div>
      <div class="cmd-block">${esc(cliCmd)}</div>
      <div style="display:flex;gap:8px;margin-top:8px">
        <button class="btn btn-secondary btn-sm" onclick="runMaterializeUI(true)">${esc(t('btnPreviewMat'))}</button>
        <button class="btn btn-primary btn-sm" onclick="runMaterializeUI(false)">${esc(t('btnApplyMat'))}</button>
      </div>
      <div id="mat-preview-area" style="margin-top:10px"></div>
    </div>

    <div class="rec-grid">
      <div class="sub-box">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
          <h3 style="margin:0">${esc(t('bundleBoxTitle'))}</h3>
          <button class="btn btn-primary btn-xs" onclick="createBundleUI()">${esc(t('btnCreateBundle'))}</button>
        </div>
        <p>${esc(t('bundleBoxDesc'))}</p>
        ${bundlesHtml}
      </div>

      <div class="sub-box">
        <h3>${esc(t('undoBoxTitle'))}</h3>
        ${snapsHtml}
      </div>
    </div>
  `;
}

async function runMaterializeUI(dryRun) {
  const target = document.getElementById('rec-target-sel').value;
  const res = await apiPost('/api/restore/materialize', { target, dry_run: dryRun });
  if (res.error) { showToast(res.error, 'err'); return; }
  if (dryRun) {
    document.getElementById('mat-preview-area').innerHTML = _renderOpsTable(res.results || []);
  } else {
    showToast(t('toastMaterialized', { n: res.actionable_count }), 'ok', res.snapshot_id);
    await refreshAll();
    renderRecoverModalBody(target);
  }
}

async function createBundleUI() {
  const res = await apiPost('/api/restore/bundle', { label: 'manual-ui-backup' });
  if (res.error) { showToast(res.error, 'err'); return; }
  showToast(t('toastBundleCreated', { id: res.id }));
  await refreshAll();
  renderRecoverModalBody(document.getElementById('rec-target-sel')?.value || 'all');
}

async function restoreBundleUI(bundleId) {
  const target = document.getElementById('rec-target-sel')?.value || 'all';
  if (!confirm(t('confirmRestoreBundle', { id: bundleId, target }))) return;
  const res = await apiPost('/api/restore/apply-bundle', { bundle_id: bundleId, target, dry_run: false });
  if (res.error) { showToast(res.error, 'err'); return; }
  showToast(t('toastBundleRestored', { id: bundleId, n: res.actionable_count }), 'ok', res.snapshot_id);
  await refreshAll();
  renderRecoverModalBody(target);
}

async function confirmRollbackUI(snapId) {
  if (!confirm(t('confirmRollback', { id: snapId }))) return;
  await quickRollback(snapId);
  renderRecoverModalBody(document.getElementById('rec-target-sel')?.value || 'all');
}

// ─── Settings Modal ───────────────────────────────────────────────────

function openSettingsModal() {
  document.getElementById('settings-modal-title').textContent = t('settingsTitle');
  document.getElementById('settings-modal-sub').textContent = t('settingsSub');
  renderSettingsModalBody();
  document.getElementById('settings-modal').classList.add('show');
}

function renderSettingsModalBody() {
  const { all_tools, config, all_discovered_workspaces } = STATE.sb;

  const toolsHtml = all_tools.map(tl => `
    <div class="list-item ${tl.enabled ? '' : 'dim'}">
      <div>
        <label class="checkbox-inline" style="font-weight:700">
          <input type="checkbox" ${tl.enabled ? 'checked' : ''} onchange="cfgUpdate({action:'toggle_tool',tool_id:'${esc(tl.id)}',enabled:this.checked})">
          <span style="color:${tl.color}">●</span> ${esc(tl.label)}
        </label>
        <div class="skill-meta mono">Global: ${esc(tl.global_dir)} | Project: ${esc(tl.project_dir)}</div>
      </div>
    </div>
  `).join('');

  const rootsHtml = (config.scan_roots || []).map(r => `
    <div class="list-item">
      <span class="mono">${esc(r)}</span>
      <button class="btn btn-danger btn-xs" onclick="cfgUpdate({action:'remove_scan_root',path:'${esc(r)}'})">${esc(t('btnRemove'))}</button>
    </div>
  `).join('');

  const wsHtml = all_discovered_workspaces.filter(w => w.is_main_repo).map(w => `
    <div class="list-item ${w.hidden ? 'dim' : ''}">
      <div>
        <strong>${esc(w.label)}</strong>
        ${w.hidden ? `<span class="badge b-red">${esc(t('badgeHidden'))}</span>` : ''}
        <div class="skill-meta mono">${esc(w.path)}</div>
      </div>
      ${w.hidden
        ? `<button class="btn btn-secondary btn-xs" onclick="cfgUpdate({action:'show_workspace',workspace_id:'${esc(w.id)}'})">${esc(t('btnShow'))}</button>`
        : `<button class="btn btn-ghost btn-xs" onclick="cfgUpdate({action:'hide_workspace',workspace_id:'${esc(w.id)}'})">${esc(t('btnHide'))}</button>`}
    </div>
  `).join('');

  document.getElementById('settings-modal-body').innerHTML = `
    <div class="sub-box">
      <h3>${esc(t('settingsAgentsH'))}</h3>
      ${toolsHtml}
    </div>
    <div class="sub-box">
      <h3>${esc(t('settingsRootsH'))}</h3>
      ${rootsHtml}
      <div style="display:flex;gap:8px;margin-top:8px">
        <input id="new-root-input" type="text" placeholder="~/code" style="flex:1;padding:6px 10px;border:1px solid var(--border-strong);border-radius:6px">
        <button class="btn btn-secondary btn-sm" onclick="addRootUI()">${esc(t('btnAddRoot'))}</button>
      </div>
    </div>
    <div class="sub-box">
      <h3>${esc(t('settingsWsH'))}</h3>
      <div style="max-height:240px;overflow-y:auto">${wsHtml}</div>
    </div>
  `;
}

async function cfgUpdate(payload) {
  const res = await apiPost('/api/config', payload);
  if (res.error) { showToast(res.error, 'err'); return; }
  await refreshAll();
  renderSettingsModalBody();
}

async function addRootUI() {
  const path = document.getElementById('new-root-input').value.trim();
  if (!path) return;
  await cfgUpdate({ action: 'add_scan_root', path });
}

// ─── Skill Content Viewer & Side-by-Side Diff Modals ──────────────────

async function openViewModal(skillNorm, wsId = null, toolId = null) {
  const qs = `skill=${encodeURIComponent(skillNorm)}`
    + (wsId ? `&workspace=${encodeURIComponent(wsId)}` : '')
    + (toolId ? `&tool=${encodeURIComponent(toolId)}` : '');
  const data = await apiGet('/api/view?' + qs);
  if (data.error) { showToast(data.error, 'err'); return; }
  STATE.view.data = data;
  STATE.view.file = data.files?.[0]?.rel || '';
  renderViewModal();
  document.getElementById('view-modal').classList.add('show');
}

function renderViewModal() {
  const { data, file } = STATE.view;
  if (!data) return;
  const sel = data.selected;
  const files = data.files || [];
  const activeFile = files.find(f => f.rel === file) || files[0];
  STATE.view.file = activeFile ? activeFile.rel : '';

  document.getElementById('view-modal-title').textContent = t('viewModalTitle', { skill: data.canonical });
  document.getElementById('view-modal-sub').textContent = `${sel.path} · md5:${sel.md5} · ${sel.mtime_iso}`;

  const slotOpts = data.slots.map(s =>
    `<option value="${esc(s.workspace)}|${esc(s.tool)}" ${s.key === sel.key ? 'selected' : ''}>
      ${esc(s.workspace_label)} · ${esc(s.tool_label)} (${s.md5}, ${s.mtime_iso})
    </option>`
  ).join('');

  const fileTabsHtml = files.map(f =>
    `<button class="file-tab ${f.rel === STATE.view.file ? 'active' : ''}" onclick="STATE.view.file='${esc(f.rel)}';renderViewModal()">
      ${esc(f.rel)} (${f.lines})
    </button>`
  ).join('');

  const lines = (activeFile?.content || '').split('\n');
  const linesHtml = lines.map((ln, idx) =>
    `<div class="viewer-line"><span class="viewer-ln">${idx + 1}</span><span class="viewer-txt">${esc(ln)}</span></div>`
  ).join('');

  document.getElementById('view-modal-body').innerHTML = `
    <div class="diff-bar">
      <span style="font-weight:600;font-size:12px">${esc(t('lblViewingCopy'))}</span>
      <select onchange="const [w,tl]=this.value.split('|');openViewModal('${esc(data.skill)}',w,tl)">${slotOpts}</select>
      <div style="flex:1"></div>
      <button class="btn btn-secondary btn-xs" onclick="copyViewerText()">${esc(t('btnCopyText'))}</button>
      ${data.slots.length >= 2 ? `<button class="btn btn-primary btn-xs" onclick="openDiffModal('${esc(data.skill)}','${esc(sel.key)}')">${esc(t('btnCompareDiff'))}</button>` : ''}
    </div>
    <div class="file-tabs">${fileTabsHtml}</div>
    <div class="viewer-code-wrap">
      <div class="viewer-code-head">
        <span class="mono"><strong>${esc(activeFile?.rel || '')}</strong></span>
        <span style="color:var(--muted)">${esc(t('viewLines', { n: lines.length }))}</span>
      </div>
      <div class="viewer-lines">${linesHtml}</div>
    </div>
  `;
}

async function copyViewerText() {
  const activeFile = (STATE.view.data?.files || []).find(f => f.rel === STATE.view.file);
  if (!activeFile) return;
  try {
    await navigator.clipboard.writeText(activeFile.content || '');
    showToast(t('toastCopied'));
  } catch {
    showToast('Copy failed', 'err');
  }
}

async function openDiffModal(skillNorm, preferredLeft = null, preferredRight = null) {
  const data = await apiGet('/api/diff?skill=' + encodeURIComponent(skillNorm));
  if (data.error) { showToast(data.error, 'err'); return; }
  STATE.diff = { data, left: '', right: '', file: '', fullContext: false };
  document.getElementById('diff-modal-title').textContent = `Diff: ${data.canonical}`;
  document.getElementById('diff-modal-sub').textContent = data.description || '';

  const slots = data.slots || [];
  if (slots.length < 2) {
    document.getElementById('diff-modal-body').innerHTML = `<div class="empty-state">${esc(t('diffOnlyOne'))}</div>`;
    document.getElementById('diff-modal').classList.add('show');
    return;
  }

  STATE.diff.left = preferredLeft && slots.some(s => s.key === preferredLeft) ? preferredLeft : slots[0].key;
  const leftSlot = slots.find(s => s.key === STATE.diff.left);
  if (preferredRight && preferredRight !== STATE.diff.left && slots.some(s => s.key === preferredRight)) {
    STATE.diff.right = preferredRight;
  } else {
    STATE.diff.right = (slots.find(s => s.key !== STATE.diff.left && s.md5 !== leftSlot.md5) || slots.find(s => s.key !== STATE.diff.left)).key;
  }
  renderDiffModal();
  document.getElementById('diff-modal').classList.add('show');
}

function _lcsDiff(a, b) {
  const n = a.length, m = b.length;
  if (n * m > 2_000_000) {
    const max = Math.max(n, m), out = [];
    for (let i = 0; i < max; i++) {
      if (i < n && i < m && a[i] === b[i]) out.push({ type: 'eq', left: a[i], right: b[i], li: i, rj: i });
      else if (i < n && i < m) out.push({ type: 'mod', left: a[i], right: b[i], li: i, rj: i });
      else if (i < n) out.push({ type: 'del', left: a[i], right: null, li: i, rj: null });
      else out.push({ type: 'add', left: null, right: b[i], li: null, rj: i });
    }
    return out;
  }
  const dp = Array.from({ length: n + 1 }, () => new Int32Array(m + 1));
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
    }
  }
  const raw = [];
  let i = 0, j = 0;
  while (i < n && j < m) {
    if (a[i] === b[j]) { raw.push({ type: 'eq', left: a[i], right: b[j], li: i, rj: j }); i++; j++; }
    else if (dp[i + 1][j] >= dp[i][j + 1]) { raw.push({ type: 'del', left: a[i], right: null, li: i, rj: null }); i++; }
    else { raw.push({ type: 'add', left: null, right: b[j], li: null, rj: j }); j++; }
  }
  while (i < n) { raw.push({ type: 'del', left: a[i], right: null, li: i, rj: null }); i++; }
  while (j < m) { raw.push({ type: 'add', left: null, right: b[j], li: null, rj: j }); j++; }
  const out = [];
  let k = 0;
  while (k < raw.length) {
    if (raw[k].type === 'del' || raw[k].type === 'add') {
      const dels = [], adds = [];
      while (k < raw.length && (raw[k].type === 'del' || raw[k].type === 'add')) {
        (raw[k].type === 'del' ? dels : adds).push(raw[k++]);
      }
      for (let x = 0; x < Math.max(dels.length, adds.length); x++) {
        if (dels[x] && adds[x]) out.push({ type: 'mod', left: dels[x].left, right: adds[x].right, li: dels[x].li, rj: adds[x].rj });
        else out.push(dels[x] || adds[x]);
      }
    } else out.push(raw[k++]);
  }
  return out;
}

function renderDiffModal() {
  const { data, left, right, fullContext } = STATE.diff;
  const slots = data.slots;
  const leftSlot = slots.find(s => s.key === left);
  const rightSlot = slots.find(s => s.key === right);
  const opts = (sel) => slots.map(s =>
    `<option value="${esc(s.key)}" ${s.key === sel ? 'selected' : ''}>${esc(s.workspace_label)} · ${esc(s.tool_label)} (${s.md5}, ${s.mtime_iso})</option>`
  ).join('');

  const lf = data.contents[left] || {}, rf = data.contents[right] || {};
  const allFiles = [...new Set([...Object.keys(lf), ...Object.keys(rf)])].sort();
  const changedFiles = allFiles.filter(f => lf[f] !== rf[f]);
  if (!STATE.diff.file || !allFiles.includes(STATE.diff.file)) STATE.diff.file = changedFiles[0] || allFiles[0] || '';

  let html = `<div class="diff-bar">
    <span style="font-weight:600;font-size:12px">${esc(t('lblLeft'))}</span>
    <select onchange="STATE.diff.left=this.value;STATE.diff.file='';renderDiffModal()">${opts(left)}</select>
    <span style="font-weight:600;font-size:12px">${esc(t('lblRight'))}</span>
    <select onchange="STATE.diff.right=this.value;STATE.diff.file='';renderDiffModal()">${opts(right)}</select>
    <div style="flex:1"></div>
    <label class="checkbox-inline"><input type="checkbox" ${fullContext ? 'checked' : ''} onchange="STATE.diff.fullContext=this.checked;renderDiffModal()"> ${esc(t('chkFullContext'))}</label>
  </div>`;

  html += `<div class="file-tabs">${allFiles.map(f => `<button class="file-tab ${f === STATE.diff.file ? 'active' : ''} ${lf[f] !== rf[f] ? 'changed' : ''}" onclick="STATE.diff.file='${esc(f)}';renderDiffModal()">${esc(f)}</button>`).join('')}</div>`;
  if (!changedFiles.length) html += `<div class="empty-state" style="padding:16px">✅ ${esc(t('diffIdentical'))}</div>`;

  const lText = lf[STATE.diff.file] ?? '', rText = rf[STATE.diff.file] ?? '';
  const rows = _lcsDiff(lText.split('\n'), rText.split('\n'));
  let visibleRows = rows;
  if (!fullContext && lText !== rText) {
    const keep = new Set();
    rows.forEach((r, idx) => {
      if (r.type !== 'eq') for (let k = Math.max(0, idx - 3); k <= Math.min(rows.length - 1, idx + 3); k++) keep.add(k);
    });
    visibleRows = [];
    let last = -1;
    rows.forEach((r, idx) => {
      if (!keep.has(idx)) return;
      if (last !== -1 && idx > last + 1) visibleRows.push({ type: 'sep', skipped: idx - last - 1 });
      visibleRows.push(r);
      last = idx;
    });
  }

  const col = (side) => visibleRows.map(r => {
    if (r.type === 'sep') return `<div class="sbs-row empty"><span class="sbs-ln">···</span><span class="sbs-code" style="color:var(--muted)">${esc(t('diffHiddenLines', { n: r.skipped }))}</span></div>`;
    const isL = side === 'left';
    const cls = r.type === 'eq' ? 'eq' : r.type === 'mod' ? (isL ? 'mod-l' : 'mod-r') : (r.type === 'del' ? (isL ? 'del' : 'empty') : (isL ? 'empty' : 'add'));
    const ln = isL ? (r.li != null ? r.li + 1 : '') : (r.rj != null ? r.rj + 1 : '');
    return `<div class="sbs-row ${cls}"><span class="sbs-ln">${ln}</span><span class="sbs-code">${esc(isL ? (r.left ?? '') : (r.right ?? ''))}</span></div>`;
  }).join('');

  html += `<div class="sbs-grid">
    <div class="sbs-col"><div class="sbs-head"><span>${esc(leftSlot.workspace_label)} · ${esc(leftSlot.tool_label)}</span><span class="mono">${esc(leftSlot.mtime_iso)}</span></div>${col('left')}</div>
    <div class="sbs-col"><div class="sbs-head"><span>${esc(rightSlot.workspace_label)} · ${esc(rightSlot.tool_label)}</span><span class="mono">${esc(rightSlot.mtime_iso)}</span></div>${col('right')}</div>
  </div>`;
  document.getElementById('diff-modal-body').innerHTML = html;
}

// ─── Modal Utilities ──────────────────────────────────────────────────

function closeModal(id) {
  document.getElementById(id)?.classList.remove('show');
}

['action-modal', 'recover-modal', 'settings-modal', 'view-modal', 'diff-modal'].forEach(id => {
  document.getElementById(id)?.addEventListener('click', e => {
    if (e.target === e.currentTarget) closeModal(id);
  });
});

document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    for (const id of ['diff-modal', 'view-modal', 'recover-modal', 'settings-modal', 'action-modal']) {
      if (document.getElementById(id)?.classList.contains('show')) {
        closeModal(id);
        break;
      }
    }
  }
});

refreshAll();
