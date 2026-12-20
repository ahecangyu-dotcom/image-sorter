'use strict';

const $ = (id) => document.getElementById(id);
const app = {
  state: null,
  view: 'home',
  queue: [],
  pos: 0,
  galPage: 1,
  galTotal: 0,
  galItems: [],
  detailItem: null,
  jobId: null,
  jobTimer: null,
  picVer: 0,
  busy: false,
};

let toastTimer = null;
function toast(msg, isError = false) {
  clearTimeout(toastTimer);
  const el = $('toast');
  el.textContent = msg;
  el.style.background = isError ? '#932f1d' : '#155747';
  el.hidden = false;
  toastTimer = setTimeout(() => { el.hidden = true; }, 4000);
}

function fmtBytes(n) {
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n / 1024).toFixed(1) + ' KB';
  if (n < 1073741824) return (n / 1048576).toFixed(1) + ' MB';
  return (n / 1073741824).toFixed(2) + ' GB';
}

function padId(id) {
  return '#' + String(id).padStart(4, '0');
}

async function api(path, opts = {}) {
  const fetchOpts = { method: opts.method || (opts.body ? 'POST' : 'GET'), cache: 'no-store', headers: {} };
  if (opts.body !== undefined) {
    fetchOpts.headers['Content-Type'] = 'application/json';
    fetchOpts.body = JSON.stringify(opts.body);
  }
  const resp = await fetch(path, fetchOpts);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw Object.assign(new Error(data.error || `请求失败 (${resp.status})`), {status: resp.status});
  return data;
}

function showConfirm(msg, okText = '确认', isDanger = false, paths = []) {
  return new Promise((resolve) => {
    const dlg = $('confirmDlg');
    $('confirmMsg').textContent = msg;
    const okBtn = $('confirmOk');
    okBtn.textContent = okText;
    okBtn.className = isDanger ? 'danger' : 'primary';
    const list = $('confirmFolders');
    if (paths.length) {
      const title = document.createElement('strong');
      title.textContent = '将清理以下空文件夹（' + paths.length + ' 个）';
      const entries = document.createElement('ul');
      entries.tabIndex = 0;
      for (const path of [...paths].sort()) {
        const li = document.createElement('li');
        li.textContent = path;
        entries.append(li);
      }
      list.replaceChildren(title, entries);
      list.hidden = false;
    }
    dlg.onclose = () => {
      list.hidden = true;
      list.replaceChildren();
      resolve(dlg.returnValue === 'confirm');
    };
    dlg.returnValue = '';
    okBtn.onclick = () => dlg.close('confirm');
    $('confirmCancel').onclick = () => dlg.close('cancel');
    dlg.showModal();
  });
}

function showPrompt(title, defaultVal = '', hint = '') {
  return new Promise((resolve) => {
    const dlg = $('promptDlg');
    $('promptTitle').textContent = title;
    const inp = $('promptInput');
    inp.value = defaultVal;
    $('promptHint').textContent = hint;
    $('promptErr').hidden = true;
    const done = (val) => { dlg.close(); resolve(val); };
    $('promptOk').onclick = () => {
      const v = inp.value.trim();
      if (!v) { $('promptErr').textContent = '名称不能为空'; $('promptErr').hidden = false; inp.focus(); return; }
      done(v);
    };
    $('promptCancel').onclick = () => done(null);
    inp.onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); $('promptOk').click(); } };
    dlg.oncancel = () => resolve(null);
    dlg.showModal();
    inp.focus();
  });
}

// --- Directory Picker ---
let dirPickerCb = null;
let dirCurrentPath = '';
let dirRequireWs = false;

async function pickFolder(button, title, initialPath, requireWs, onSelect) {
  const label = button.textContent;
  button.disabled = true;
  button.textContent = '正在等待选择文件夹…';
  let result;
  try {
    result = await api('/api/fs/pick-folder', {body: {title, initial_path: initialPath}});
    if (result.cancelled) return;
    if (!result.path) throw new Error(result.error || '无法打开系统窗口');
  } catch (e) {
    if (e.status === 409) return toast(e.message, true);
    toast(e.message + '，已改用页面内目录浏览', true);
    return openDirPicker(title, initialPath, requireWs, onSelect);
  } finally {
    button.disabled = false;
    button.textContent = label;
  }
  await onSelect(result.path);
}

async function openDirPicker(title, initialPath, requireWs, onSelect) {
  dirPickerCb = onSelect;
  dirRequireWs = requireWs;
  $('dirTitle').textContent = title;
  $('dirErr').hidden = true;
  $('dirDlg').showModal();
  await loadDir(initialPath || '');
}

async function loadDir(pathStr) {
  $('dirErr').hidden = true;
  try {
    const data = await api('/api/fs/list?path=' + encodeURIComponent(pathStr || ''));
    dirCurrentPath = data.path || '';
    $('dirPathInput').value = dirCurrentPath;
    $('dirUpBtn').disabled = !data.parent;
    $('dirUpBtn').onclick = () => loadDir(data.parent);

    const drivesEl = $('dirDrives');
    drivesEl.replaceChildren(...(data.drives || []).map((d) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'sm';
      b.textContent = d;
      b.onclick = () => loadDir(d);
      return b;
    }));

    const listEl = $('dirList');
    if (!data.dirs.length) {
      const empty = document.createElement('div');
      empty.className = 'dir-row muted';
      empty.textContent = '（无子目录）';
      listEl.replaceChildren(empty);
    } else {
      listEl.replaceChildren(...data.dirs.map((d) => {
        const row = document.createElement('div');
        row.className = 'dir-row';
        const nameSpan = document.createElement('span');
        nameSpan.textContent = d.name;
        row.append(nameSpan);
        if (d.is_workspace) {
          const pill = document.createElement('span');
          pill.className = 'pill';
          pill.textContent = '工作区';
          row.append(pill);
        }
        row.onclick = () => loadDir(d.path);
        return row;
      }));
    }
    $('dirSelect').disabled = !dirCurrentPath || (dirRequireWs && !data.is_workspace);
  } catch (e) {
    $('dirErr').textContent = e.message;
    $('dirErr').hidden = false;
  }
}

$('dirGoBtn').onclick = () => loadDir($('dirPathInput').value.trim());
$('dirPathInput').onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); $('dirGoBtn').click(); } };
$('dirCancel').onclick = () => $('dirDlg').close();
$('dirSelect').onclick = () => {
  $('dirDlg').close();
  if (dirPickerCb && dirCurrentPath) dirPickerCb(dirCurrentPath);
};

// --- Navigation & Global State ---
async function refreshState() {
  app.state = await api('/api/state');
  const st = app.state;
  $('appVersion').textContent = 'ImageSorter v' + (st.app_version || '0.1.0');
  const hasWs = !!st.has_workspace;
  $('wsBadge').hidden = !hasWs;
  if (hasWs) $('wsBadge').textContent = st.name;
  $('navWs').hidden = !hasWs;
  $('navGallery').hidden = !hasWs;
  $('navReport').hidden = !hasWs;
  $('navMerge').hidden = !hasWs || app.view === 'wizard';
  $('undoBtn').hidden = !hasWs;

  if (hasWs) {
    $('navUnsorted').textContent = st.unsorted_count;
    $('undoBtn').disabled = !st.can_undo;
    $('undoBtn').title = st.undo_label || '没有可撤销的操作';
    if (st.duplicate_group_count > 0 && app.view !== 'wizard') {
      $('dupBannerText').textContent = `发现 ${st.duplicate_group_count} 组完全重复图片（多出 ${st.duplicate_extra_count} 张），建议只保留一份。`;
      $('dupBanner').hidden = false;
    } else {
      $('dupBanner').hidden = true;
    }
  } else {
    $('dupBanner').hidden = true;
  }
}

async function switchView(view) {
  app.view = view;
  for (const id of ['viewHome', 'viewWizard', 'viewWorkspace', 'viewGallery', 'viewReport']) {
    $(id).hidden = true;
  }
  for (const btn of $('topNav').querySelectorAll('button[data-view]')) {
    btn.classList.toggle('active-nav', btn.dataset.view === view);
  }
  await refreshState();
  if (view === 'home') {
    $('viewHome').hidden = false;
    await loadRecent();
  } else if (view === 'wizard') {
    $('viewWizard').hidden = false;
  } else if (view === 'workspace') {
    if (!app.state.has_workspace) return switchView('home');
    $('viewWorkspace').hidden = false;
    await loadWorkspace();
  } else if (view === 'gallery') {
    if (!app.state.has_workspace) return switchView('home');
    $('viewGallery').hidden = false;
    await loadGallery(true);
  } else if (view === 'report') {
    if (!app.state.has_workspace) return switchView('home');
    $('viewReport').hidden = false;
    await loadReport();
  }
}

$('navHome').onclick = () => switchView('home');
$('navWs').onclick = () => switchView('workspace');
$('navGallery').onclick = () => switchView('gallery');
$('navReport').onclick = () => switchView('report');
$('dupBannerGo').onclick = () => switchView('report');

// --- Home & Recent ---
async function loadRecent() {
  const data = await api('/api/recent');
  const list = $('recentList');
  if (!data.items.length) {
    const p = document.createElement('p');
    p.className = 'muted';
    p.textContent = '暂无最近打开的工作区，点击上方「新建整理项目」开始。';
    list.replaceChildren(p);
    return;
  }
  list.replaceChildren(...data.items.map((it) => {
    const row = document.createElement('div');
    row.className = 'recent-item';
    const left = document.createElement('div');
    const title = document.createElement('strong');
    title.textContent = it.name || it.path;
    const sub = document.createElement('div');
    sub.className = 'muted small mono';
    sub.textContent = `${it.path} · ${it.item_count ?? '-'} 张 · ${it.last_opened || ''}`;
    left.append(title, sub);
    const right = document.createElement('div');
    right.className = 'row gap';
    if (it.exists) {
      const openBtn = document.createElement('button');
      openBtn.type = 'button';
      openBtn.className = 'primary sm';
      openBtn.textContent = '打开';
      openBtn.onclick = async () => {
        try {
          await api('/api/workspace/open', { body: { path: it.path } });
          await switchView('workspace');
        } catch (e) { toast(e.message, true); }
      };
      right.append(openBtn);
    } else {
      const miss = document.createElement('span');
      miss.className = 'err';
      miss.textContent = '路径不存在';
      right.append(miss);
    }
    const rmBtn = document.createElement('button');
    rmBtn.type = 'button';
    rmBtn.className = 'sm';
    rmBtn.textContent = '移除记录';
    rmBtn.onclick = async () => {
      await api('/api/recent/remove', { body: { path: it.path } });
      await loadRecent();
    };
    right.append(rmBtn);
    row.append(left, right);
    return row;
  }));
}

$('btnNewProject').onclick = () => {
  showWizardStep('wizStepSetup');
  switchView('wizard');
};
$('btnOpenWorkspace').onclick = () => {
  pickFolder($('btnOpenWorkspace'), '打开已有工作区', '', true, async (path) => {
    try {
      await api('/api/workspace/open', { body: { path } });
      await switchView('workspace');
    } catch (e) { toast(e.message, true); }
  });
};

// --- Wizard ---
function showWizardStep(stepId) {
  for (const id of ['wizStepSetup', 'wizStepScanning', 'wizStepConfirm', 'wizStepCopying', 'wizStepDone']) {
    $(id).hidden = id !== stepId;
  }
}

function defaultWorkspaceFor(srcPath) {
  const clean = srcPath.replace(/[\\/]+$/, '');
  const sep = clean.includes('\\') ? '\\' : '/';
  const idx = clean.lastIndexOf(sep);
  const parent = idx > 0 ? clean.slice(0, idx) : clean;
  const name = idx >= 0 ? clean.slice(idx + 1) : 'photos';
  const now = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  const stamp = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
  return `${parent}${sep}${name}-整理结果-${stamp}`;
}

$('wizPickSource').onclick = () => pickFolder($('wizPickSource'), '选择源文件夹', $('wizSource').value.trim(), false, (p) => {
  $('wizSource').value = p;
  if (!$('wizWorkspace').value.trim()) $('wizWorkspace').value = defaultWorkspaceFor(p);
});
$('wizPickWs').onclick = () => pickFolder($('wizPickWs'), '选择输出工作区空目录', $('wizWorkspace').value.trim(), false, (p) => {
  $('wizWorkspace').value = p;
});
$('wizBackHome').onclick = () => switchView('home');

$('wizStartScan').onclick = async () => {
  const source_dir = $('wizSource').value.trim();
  const workspace_dir = $('wizWorkspace').value.trim();
  if (!source_dir) return toast('请先选择源文件夹', true);
  if (!workspace_dir) return toast('请指定输出工作区路径', true);
  const extra_excludes = $('optExtraExcludes').value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
  try {
    const res = await api('/api/import', {
      body: {
        source_dir,
        workspace_dir,
        options: {
          include_subfolders: $('optSubfolders').checked,
          ignore_hidden: $('optHidden').checked,
          extra_excludes,
        },
      },
    });
    app.jobId = res.job_id;
    showWizardStep('wizStepScanning');
    pollJob();
  } catch (e) { toast(e.message, true); }
};

function pollJob() {
  clearTimeout(app.jobTimer);
  if (!app.jobId) return;
  api('/api/jobs/' + app.jobId).then((job) => {
    if (job.phase === 'scanning') {
      const p = job.progress || {};
      $('scanProgText').textContent = `已扫描 ${p.scanned_files || 0} 个文件，发现支持图片 ${p.found_images || 0} 张，跳过 ${p.skipped || 0}，错误 ${p.errors || 0}（耗时 ${job.elapsed_sec}s）`;
      $('scanProgPath').textContent = p.current_path || '';
      app.jobTimer = setTimeout(pollJob, 250);
    } else if (job.phase === 'awaiting_confirm') {
      renderScanConfirm(job.scan_summary);
      showWizardStep('wizStepConfirm');
    } else if (job.phase === 'copying') {
      const p = job.progress || {};
      $('copyProgText').textContent = `已复制 ${p.copied || 0} / ${p.total || 0} 张（${fmtBytes(p.copied_bytes || 0)}），跳过重复 ${p.skipped_duplicates || 0}，错误 ${p.errors || 0}（耗时 ${job.elapsed_sec}s）`;
      $('copyProgPath').textContent = p.current_path || '';
      app.jobTimer = setTimeout(pollJob, 250);
    } else if (job.phase === 'done') {
      renderImportDone(job.import_report);
      showWizardStep('wizStepDone');
      refreshState();
    } else if (job.phase === 'cancelled') {
      toast('已取消导入');
      showWizardStep('wizStepSetup');
    } else if (job.phase === 'error') {
      toast(job.error || '导入失败', true);
      showWizardStep('wizStepSetup');
    }
  }).catch((e) => toast(e.message, true));
}

function statBox(num, lbl) {
  const d = document.createElement('div');
  d.className = 'stat-box';
  d.innerHTML = `<div class="num"></div><div class="lbl"></div>`;
  d.querySelector('.num').textContent = num;
  d.querySelector('.lbl').textContent = lbl;
  return d;
}

function renderScanConfirm(s) {
  $('confirmStats').replaceChildren(
    statBox(s.supported_count, '支持的图片'),
    statBox(fmtBytes(s.total_copy_bytes), '预计复制大小'),
    statBox(s.unsupported_count, '不支持格式跳过'),
    statBox(s.error_count, '损坏/读取错误'),
    statBox(fmtBytes(s.free_disk_bytes), '目标盘可用空间'),
  );
  $('confirmDiskWarn').hidden = s.disk_space_ok;

  const catsBlock = $('confirmCatsBlock');
  if ((s.detected_categories && s.detected_categories.length) || (s.rejected_category_dirs && s.rejected_category_dirs.length)) {
    catsBlock.hidden = false;
    const list = $('confirmCatsList');
    list.replaceChildren(...(s.detected_categories || []).map((c) => {
      const lbl = document.createElement('label');
      lbl.className = 'chk';
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.checked = true;
      cb.value = c.name;
      lbl.append(cb, document.createTextNode(`${c.name}（${c.count} 张）`));
      return lbl;
    }));
    const rej = s.rejected_category_dirs || [];
    $('confirmCatsRejected').textContent = rej.length
      ? '以下目录未列为候选分类（图片将进入待分类）：' + rej.map((r) => `${r.name}（${r.reason}）`).join('；')
      : '';
  } else {
    catsBlock.hidden = true;
  }

  const dup = s.duplicate_summary || { group_count: 0 };
  if (dup.group_count > 0) {
    $('confirmDupMsg').textContent = `发现 ${dup.group_count} 组完全重复图片（共 ${dup.total_count} 张，多出的 ${dup.extra_count} 张约占 ${fmtBytes(dup.wasted_bytes)}）：建议只保留一份。`;
    $('confirmDupChoices').hidden = false;
  } else {
    $('confirmDupMsg').textContent = '未发现完全重复图片。';
    $('confirmDupChoices').hidden = true;
  }

  const issues = [];
  if (s.unsupported_samples && s.unsupported_samples.length) {
    issues.push('不支持格式样例：' + s.unsupported_samples.slice(0, 5).map((x) => `${x.path}（${x.reason}）`).join('；'));
  }
  if (s.error_samples && s.error_samples.length) {
    issues.push('错误样例：' + s.error_samples.slice(0, 5).map((x) => `${x.path}（${x.reason}）`).join('；'));
  }
  $('confirmIssues').textContent = issues.join(' | ');
  $('wizStartCopy').disabled = s.supported_count === 0;
}

$('wizCancelScan').onclick = async () => { if (app.jobId) await api(`/api/jobs/${app.jobId}/cancel`, { method: 'POST' }); };
$('wizBackSetup').onclick = async () => {
  if (app.jobId) await api(`/api/jobs/${app.jobId}/cancel`, { method: 'POST' });
  showWizardStep('wizStepSetup');
};
$('wizStartCopy').onclick = async () => {
  const import_categories = [...$('confirmCatsList').querySelectorAll('input:checked')].map((x) => x.value);
  const keep_category_assignment = $('optKeepAssign').checked;
  const dupRadio = document.querySelector('input[name="dupMode"]:checked');
  const duplicate_mode = dupRadio ? dupRadio.value : 'keep_one';
  try {
    await api(`/api/jobs/${app.jobId}/confirm`, {
      body: { import_categories, keep_category_assignment, duplicate_mode },
    });
    showWizardStep('wizStepCopying');
    pollJob();
  } catch (e) { toast(e.message, true); }
};
$('wizCancelCopy').onclick = async () => {
  if (await showConfirm('确定取消复制并清理本次新建的工作区吗？源文件夹不受影响。', '确认取消', true)) {
    if (app.jobId) await api(`/api/jobs/${app.jobId}/cancel`, { method: 'POST' });
  }
};

function renderImportDone(rep) {
  $('doneSummary').replaceChildren(
    statBox(rep.imported_count, '已导入图片'),
    statBox(fmtBytes(rep.copied_bytes), '总大小'),
    statBox((rep.skipped_duplicates || []).length, '重复跳过'),
    statBox((rep.unsupported || []).length, '不支持格式'),
    statBox((rep.errors || []).length, '错误数'),
  );
  if (rep.duplicate_mode === 'keep_all' && app.state && app.state.duplicate_group_count > 0) {
    $('doneDupHint').textContent = `当前保留了 ${app.state.duplicate_group_count} 组重复图片，可在整理报告中随时清理。`;
    $('doneDupHint').hidden = false;
  } else {
    $('doneDupHint').hidden = true;
  }
}
$('wizGoWorkspace').onclick = () => switchView('workspace');
$('wizGoReport').onclick = () => switchView('report');

// --- Workspace Sorter ---
async function loadWorkspace() {
  await refreshState();
  const st = app.state;
  $('sideUnsortedCnt').textContent = st.unsorted_count;
  $('wsSourcePath').textContent = st.source_dir || '（未记录）';

  const sideList = $('sideCatList');
  sideList.replaceChildren(...st.categories.map((c) => {
    const row = document.createElement('div');
    row.className = 'side-item';
    const left = document.createElement('span');
    left.textContent = `${c.name} (${c.count})`;
    left.onclick = () => { $('galCat').value = c.name; switchView('gallery'); };
    const acts = document.createElement('span');
    acts.className = 'side-actions';
    const ren = document.createElement('button');
    ren.type = 'button';
    ren.textContent = '改';
    ren.title = '重命名分类';
    ren.onclick = async (e) => {
      e.stopPropagation();
      const nn = await showPrompt(`重命名分类「${c.name}」`, c.name, '1–24 字，不含非法字符');
      if (!nn || nn === c.name) return;
      try {
        await api('/api/categories/' + encodeURIComponent(c.name), { method: 'PATCH', body: { name: nn, version: app.state.version } });
        toast(`已将分类重命名为「${nn}」`);
        await loadWorkspace();
      } catch (err) { toast(err.message, true); }
    };
    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'danger';
    del.textContent = '删';
    del.disabled = c.count > 0;
    del.title = c.count > 0 ? '仅空分类可删除' : '删除空分类';
    del.onclick = async (e) => {
      e.stopPropagation();
      if (!await showConfirm(`确认删除空分类「${c.name}」？`, '确认删除', true)) return;
      try {
        await api('/api/categories/' + encodeURIComponent(c.name), { method: 'DELETE', body: { version: app.state.version } });
        toast(`已删除空分类「${c.name}」`);
        await loadWorkspace();
      } catch (err) { toast(err.message, true); }
    };
    acts.append(ren, del);
    row.append(left, acts);
    return row;
  }));

  const res = await api('/api/items?category=&status=active&sort=time_asc&page=1&page_size=200');
  app.queue = res.items;
  if (app.pos >= app.queue.length) app.pos = Math.max(0, app.queue.length - 1);
  renderSorterItem();
}

function renderSorterItem() {
  const item = app.queue[app.pos];
  $('sorterEmpty').hidden = !!item;
  $('sorterGrid').hidden = !item;
  if (!item) return;

  $('btnPrev').disabled = app.pos === 0;
  $('btnNext').disabled = app.pos >= app.queue.length - 1;
  $('sortCounter').textContent = `${app.pos + 1} / ${app.queue.length}`;
  const vq = app.picVer ? '?t=' + app.picVer : '';
  $('sortPic').src = `/api/items/${item.id}/preview${vq}`;
  $('sortOpenFull').href = `/api/items/${item.id}/full${vq}`;
  $('sortId').textContent = padId(item.id);
  $('sortFmt').textContent = item.format;
  $('sortDisplayName').textContent = item.display_name;
  $('sortOrigName').textContent = '原文件名：' + item.original_name;
  $('sortMeta').textContent = `${item.taken_at || '时间未知'} · 来源 ${item.time_source}（${item.time_confidence}）· ${item.width || '?'}×${item.height || '?'} · ${fmtBytes(item.size_bytes)}`;
  const origStem = item.original_name.replace(/\.[^.]+$/, '');
  $('sortRenameInput').value = item.custom_name || origStem;
  $('btnSortEdit').disabled = !item.editable;
  $('btnSortEdit').title = item.editable ? '旋转、翻转或裁剪' : `暂不支持编辑 ${item.format} 格式`;

  const btns = app.state.categories.map((c) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.textContent = c.name;
    b.onclick = () => doClassify(item.id, c.name);
    return b;
  });
  const addBtn = document.createElement('button');
  addBtn.type = 'button';
  addBtn.className = 'add-cat-btn';
  addBtn.id = 'btnSortAddCatMove';
  addBtn.textContent = '＋ 新建分类并移入…';
  addBtn.onclick = async () => {
    const name = await showPrompt(`新建分类并移入 ${padId(item.id)}`, '', '将创建同名分类文件夹并移入当前图片');
    if (!name) return;
    try {
      const cRes = await api('/api/categories', { body: { name, version: app.state.version } });
      await api(`/api/items/${item.id}/classify`, { body: { category: name, version: cRes.version } });
      toast(`已新建分类「${name}」并移入 ${padId(item.id)}`);
      await loadWorkspace();
    } catch (e) { toast(e.message, true); }
  };
  btns.push(addBtn);
  $('sortChoices').replaceChildren(...btns);
}

async function doClassify(itemId, category) {
  if (app.busy) return;
  app.busy = true;
  try {
    await api(`/api/items/${itemId}/classify`, { body: { category, version: app.state.version } });
    toast(`已移入「${category || '待分类'}」`);
    await loadWorkspace();
  } catch (e) { toast(e.message, true); }
  finally { app.busy = false; }
}

$('btnPrev').onclick = () => { if (app.pos > 0) { app.pos--; renderSorterItem(); } };
$('btnNext').onclick = () => { if (app.pos < app.queue.length - 1) { app.pos++; renderSorterItem(); } };
$('emptyGoGallery').onclick = () => switchView('gallery');
$('emptyGoReport').onclick = () => switchView('report');
$('btnSideAddCat').onclick = async () => {
  const name = await showPrompt('新建分类文件夹', '', '1–24 字，不含非法字符');
  if (!name) return;
  try {
    await api('/api/categories', { body: { name, version: app.state.version } });
    toast(`已新建分类「${name}」`);
    await loadWorkspace();
  } catch (e) { toast(e.message, true); }
};
$('btnSortRename').onclick = async () => {
  const item = app.queue[app.pos];
  if (!item) return;
  const name = $('sortRenameInput').value.trim();
  try {
    await api(`/api/items/${item.id}/rename`, { body: { name, version: app.state.version } });
    toast(`已更新 ${padId(item.id)} 名称`);
    await loadWorkspace();
  } catch (e) { toast(e.message, true); }
};
$('btnSortEdit').onclick = () => {
  const item = app.queue[app.pos];
  if (item && item.editable) openEditor(item, async () => { app.picVer = Date.now(); await loadWorkspace(); });
};
$('btnSortDelete').onclick = async () => {
  const item = app.queue[app.pos];
  if (!item) return;
  if (!await showConfirm(`确认删除 ${padId(item.id)}？图片将移入工作区回收站，可用撤销恢复。`, '确认删除', true)) return;
  try {
    await api(`/api/items/${item.id}/delete`, { body: { version: app.state.version } });
    toast(`已删除 ${padId(item.id)}`);
    await loadWorkspace();
  } catch (e) { toast(e.message, true); }
};

$('undoBtn').onclick = async () => {
  if (!app.state || !app.state.can_undo) return;
  if (!await showConfirm(`确认撤销上一步「${app.state.undo_label}」？`, '确认撤销')) return;
  try {
    await api('/api/undo', { body: { version: app.state.version } });
    app.picVer = Date.now();
    toast('已撤销上一步');
    await switchView(app.view);
  } catch (e) { toast(e.message, true); }
};

document.addEventListener('keydown', (e) => {
  if (app.view !== 'workspace' || document.querySelector('dialog[open]')) return;
  if (['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName)) return;
  if (e.key === 'ArrowLeft') $('btnPrev').click();
  if (e.key === 'ArrowRight') $('btnNext').click();
});

// --- Gallery ---
async function loadGallery(resetCatOptions = false) {
  if (resetCatOptions) {
    const sel = $('galCat');
    const prev = sel.value || '__all__';
    sel.replaceChildren(new Option('全部分类', '__all__'), new Option('待分类', ''));
    for (const c of app.state.categories) sel.add(new Option(`${c.name} (${c.count})`, c.name));
    sel.value = [...sel.options].some((o) => o.value === prev) ? prev : '__all__';
  }
  const catVal = $('galCat').value;
  const q = $('galQuery').value.trim();
  const sort = $('galSort').value;
  const params = new URLSearchParams({ status: 'active', sort, page: String(app.galPage), page_size: '60' });
  if (catVal !== '__all__') params.set('category', catVal);
  if (q) params.set('q', q);

  const data = await api('/api/items?' + params.toString());
  app.galTotal = data.total;
  app.galItems = data.items;
  $('galCount').textContent = `共 ${data.total} 张`;
  const totalPages = Math.max(1, Math.ceil(data.total / data.page_size));
  $('galPageInfo').textContent = `${data.page} / ${totalPages}`;
  $('galPrev').disabled = data.page <= 1;
  $('galNext').disabled = data.page >= totalPages;

  const vq = app.picVer ? '?t=' + app.picVer : '';
  $('galGrid').replaceChildren(...data.items.map((it) => {
    const card = document.createElement('div');
    card.className = 'gal-card';
    const img = document.createElement('img');
    img.loading = 'lazy';
    img.src = `/api/items/${it.id}/thumb${vq}`;
    img.alt = it.display_name;
    const meta = document.createElement('div');
    meta.className = 'meta';
    meta.innerHTML = `<div class="row between"><span class="mono">${padId(it.id)}</span><span class="pill"></span></div><div class="name"></div><div class="muted small"></div>`;
    meta.querySelector('.pill').textContent = it.category || '待分类';
    meta.querySelector('.name').textContent = it.display_name;
    meta.querySelector('.muted').textContent = it.taken_at || '时间未知';
    card.append(img, meta);
    card.onclick = () => openDetail(it);
    return card;
  }));
}

$('galCat').onchange = () => { app.galPage = 1; loadGallery(); };
$('galSort').onchange = () => { app.galPage = 1; loadGallery(); };
$('galQuery').oninput = () => { app.galPage = 1; loadGallery(); };
$('galPrev').onclick = () => { if (app.galPage > 1) { app.galPage--; loadGallery(); } };
$('galNext').onclick = () => { app.galPage++; loadGallery(); };

function openDetail(item) {
  app.detailItem = item;
  const vq = app.picVer ? '?t=' + app.picVer : '';
  $('detTitle').textContent = `${padId(item.id)} · ${item.display_name}`;
  $('detPic').src = `/api/items/${item.id}/preview${vq}`;
  $('detOpenFull').href = `/api/items/${item.id}/full${vq}`;
  $('detMeta').textContent = `原文件名：${item.original_name} | 时间：${item.taken_at || '未知'}（${item.time_source}/${item.time_confidence}）| 尺寸：${item.width}×${item.height} | 大小：${fmtBytes(item.size_bytes)} | 格式：${item.format}`;
  const sel = $('detCatSelect');
  sel.replaceChildren(new Option('待分类', ''));
  for (const c of app.state.categories) sel.add(new Option(c.name, c.name));
  sel.value = item.category || '';
  const origStem = item.original_name.replace(/\.[^.]+$/, '');
  $('detRenameInput').value = item.custom_name || origStem;
  $('detEditBtn').disabled = !item.editable;
  $('detEditBtn').title = item.editable ? '编辑图片' : `暂不支持编辑 ${item.format}`;
  $('detailDlg').showModal();
}

$('detClose').onclick = () => $('detailDlg').close();
$('detMoveBtn').onclick = async () => {
  const it = app.detailItem;
  if (!it) return;
  try {
    await api(`/api/items/${it.id}/classify`, { body: { category: $('detCatSelect').value, version: app.state.version } });
    $('detailDlg').close();
    toast('已更改分类');
    await refreshState();
    await loadGallery(true);
  } catch (e) { toast(e.message, true); }
};
$('detRenameBtn').onclick = async () => {
  const it = app.detailItem;
  if (!it) return;
  try {
    await api(`/api/items/${it.id}/rename`, { body: { name: $('detRenameInput').value.trim(), version: app.state.version } });
    $('detailDlg').close();
    toast('已改名');
    await refreshState();
    await loadGallery();
  } catch (e) { toast(e.message, true); }
};
$('detEditBtn').onclick = () => {
  const it = app.detailItem;
  if (!it || !it.editable) return;
  $('detailDlg').close();
  openEditor(it, async () => { app.picVer = Date.now(); await refreshState(); await loadGallery(); });
};
$('detDeleteBtn').onclick = async () => {
  const it = app.detailItem;
  if (!it) return;
  if (!await showConfirm(`确认删除 ${padId(it.id)}？将移入回收站，可用撤销恢复。`, '确认删除', true)) return;
  try {
    await api(`/api/items/${it.id}/delete`, { body: { version: app.state.version } });
    $('detailDlg').close();
    toast('已删除');
    await refreshState();
    await loadGallery(true);
  } catch (e) { toast(e.message, true); }
};

// --- Report & Duplicate Cleanup ---
async function loadReport() {
  const rep = await api('/api/report');
  $('repStats').replaceChildren(
    statBox(rep.total_active, '有效图片'),
    statBox(rep.unsorted_count, '待分类'),
    statBox(rep.total_deleted, '回收站（已删除）'),
    statBox(rep.categories.length, '自定义分类数'),
    statBox(rep.duplicate_groups.length, '未清理重复组'),
  );
  $('repCats').innerHTML = rep.categories.map((c) => `<div>${c.name}：<strong>${c.count}</strong> 张</div>`).join('') || '<div class="muted">暂无自定义分类</div>';
  $('repTime').innerHTML = Object.entries(rep.time_source_counts || {}).map(([k, v]) => `<div>${k}：<strong>${v}</strong> 张</div>`).join('');

  const dupBox = $('repDups');
  const groups = rep.duplicate_groups || [];
  $('btnCleanAllDups').hidden = groups.length === 0;
  if (!groups.length) {
    dupBox.textContent = '未发现完全重复图片。';
  } else {
    dupBox.replaceChildren(...groups.map((g) => {
      const div = document.createElement('div');
      div.className = 'dup-group';
      const head = document.createElement('div');
      head.className = 'row between';
      const title = document.createElement('strong');
      title.textContent = `重复组 ${g.group}（共 ${g.count} 张，建议保留 ${padId(g.keeper_id)}）`;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'danger sm';
      btn.textContent = '清理本组（其余移入回收站）';
      btn.onclick = async () => {
        if (!await showConfirm(`确认清理重复组 ${g.group}？将保留 ${padId(g.keeper_id)}，其余 ${g.count - 1} 张移入回收站（可撤销）。`, '确认清理', true)) return;
        try {
          await api('/api/duplicates/cleanup', { body: { group: g.group, version: app.state.version } });
          toast(`已清理重复组 ${g.group}`);
          await refreshState();
          await loadReport();
        } catch (e) { toast(e.message, true); }
      };
      head.append(title, btn);

      const members = document.createElement('div');
      members.className = 'dup-members';
      for (const m of g.members) {
        const c = document.createElement('div');
        c.className = 'dup-card' + (m.id === g.keeper_id ? ' keeper' : '');
        const img = document.createElement('img');
        img.loading = 'lazy';
        img.src = `/api/items/${m.id}/thumb`;
        const info = document.createElement('div');
        info.textContent = `${padId(m.id)} ${m.id === g.keeper_id ? '[推荐保留]' : ''} · ${m.category || '待分类'} · ${m.taken_at || '时间未知'}`;
        c.append(img, info);
        members.append(c);
      }
      div.append(head, members);
      return div;
    }));
  }

  const imp = rep.import_report || {};
  const lines = [];
  if (imp.skipped_non_image) lines.push(`非图片跳过：${imp.skipped_non_image} 个`);
  if ((imp.skipped_duplicates || []).length) lines.push(`导入时已跳过重复：${imp.skipped_duplicates.length} 张`);
  if ((imp.unsupported || []).length) lines.push(`不支持格式（${imp.unsupported.length}）：` + imp.unsupported.slice(0, 10).map((x) => `${x.path}（${x.reason}）`).join('；'));
  if ((imp.errors || []).length) lines.push(`错误（${imp.errors.length}）：` + imp.errors.slice(0, 10).map((x) => `${x.path}（${x.reason}）`).join('；'));
  $('repImportIssues').textContent = lines.join(' | ') || '导入过程无异常或跳过记录。';
}

$('btnCleanAllDups').onclick = async () => {
  if (!await showConfirm('确认一键清理全部重复组？每组仅保留时间最早的一张，其余移入回收站（可一键撤销）。', '确认全部清理', true)) return;
  try {
    const res = await api('/api/duplicates/cleanup', { body: { version: app.state.version } });
    toast(`已清理 ${res.removed_count} 张重复图片`);
    await refreshState();
    await loadReport();
  } catch (e) { toast(e.message, true); }
};

// --- Image Editor + Crop Loupe ---
const ed = { img: null, item: null, onDone: null, ops: [], crop: null, drag: null, corner: 'se', off: document.createElement('canvas'), scale: 1 };

function edRenderBase() {
  const c = ed.off, ctx = c.getContext('2d');
  c.width = ed.img.naturalWidth;
  c.height = ed.img.naturalHeight;
  ctx.clearRect(0, 0, c.width, c.height);
  ctx.drawImage(ed.img, 0, 0);
  for (const s of ed.ops) {
    const tmp = document.createElement('canvas'), tctx = tmp.getContext('2d');
    if (s.op === 'rotate') {
      const deg = s.deg;
      tmp.width = deg === 180 ? c.width : c.height;
      tmp.height = deg === 180 ? c.height : c.width;
      tctx.translate(tmp.width / 2, tmp.height / 2);
      tctx.rotate((deg * Math.PI) / 180);
      tctx.drawImage(c, -c.width / 2, -c.height / 2);
    } else if (s.op === 'flip') {
      tmp.width = c.width;
      tmp.height = c.height;
      tctx.translate(s.axis === 'h' ? c.width : 0, s.axis === 'v' ? c.height : 0);
      tctx.scale(s.axis === 'h' ? -1 : 1, s.axis === 'v' ? -1 : 1);
      tctx.drawImage(c, 0, 0);
    }
    c.width = tmp.width;
    c.height = tmp.height;
    c.getContext('2d').drawImage(tmp, 0, 0);
  }
}

function edNearestCorner(p) {
  if (!ed.crop) return 'se';
  const { x, y, w, h } = ed.crop;
  let best = 'se', bd = Infinity;
  for (const [k, [cx, cy]] of Object.entries({ nw: [x, y], ne: [x + w, y], sw: [x, y + h], se: [x + w, y + h] })) {
    const d = (p.x - cx) ** 2 + (p.y - cy) ** 2;
    if (d < bd) { bd = d; best = k; }
  }
  return best;
}

function edDrawLoupe() {
  const wrap = $('editLoupeWrap');
  if (!ed.crop || !ed.off.width || !ed.off.height) { wrap.hidden = true; return; }
  wrap.hidden = false;
  const corner = ed.corner || 'se';
  wrap.style.left = corner === 'ne' ? '10px' : 'auto';
  wrap.style.right = corner === 'ne' ? 'auto' : '10px';
  const { x, y, w, h } = ed.crop;
  const cx = corner.includes('w') ? x : x + w;
  const cy = corner.includes('n') ? y : y + h;
  const cv = $('editLoupe'), cssSize = cv.clientWidth || 160, dpr = window.devicePixelRatio || 1;
  const M = Math.round(cssSize * dpr);
  if (cv.width !== M || cv.height !== M) { cv.width = M; cv.height = M; }
  const ctx = cv.getContext('2d');
  const zoom = Math.min(ed.off.width, ed.off.height) < 20 ? 2 : 4;
  const srcSide = cssSize / zoom, sx = cx - srcSide / 2, sy = cy - srcSide / 2;
  ctx.fillStyle = '#101917';
  ctx.fillRect(0, 0, M, M);
  ctx.imageSmoothingEnabled = false;
  const W = ed.off.width, H = ed.off.height;
  const sx0 = Math.max(0, sx), sy0 = Math.max(0, sy), sx1 = Math.min(W, sx + srcSide), sy1 = Math.min(H, sy + srcSide);
  if (sx1 > sx0 && sy1 > sy0) {
    ctx.drawImage(ed.off, sx0, sy0, sx1 - sx0, sy1 - sy0, (sx0 - sx) * zoom * dpr, (sy0 - sy) * zoom * dpr, (sx1 - sx0) * zoom * dpr, (sy1 - sy0) * zoom * dpr);
  }
  const mid = M / 2, dirX = corner.includes('w') ? 1 : -1, dirY = corner.includes('n') ? 1 : -1;
  ctx.strokeStyle = '#ffffff';
  ctx.lineWidth = Math.max(1.5, 1.5 * dpr);
  ctx.beginPath(); ctx.moveTo(mid, mid); ctx.lineTo(mid + dirX * M, mid); ctx.moveTo(mid, mid); ctx.lineTo(mid, mid + dirY * M); ctx.stroke();
  ctx.strokeStyle = 'rgba(126,168,155,0.75)';
  ctx.lineWidth = Math.max(1, dpr);
  ctx.setLineDash([3 * dpr, 3 * dpr]);
  ctx.beginPath(); ctx.moveTo(mid, mid); ctx.lineTo(mid - dirX * M, mid); ctx.moveTo(mid, mid); ctx.lineTo(mid, mid - dirY * M); ctx.stroke();
  ctx.setLineDash([]);
  ctx.fillStyle = '#155747';
  ctx.strokeStyle = '#ffffff';
  const r = 3.5 * dpr;
  ctx.fillRect(mid - r, mid - r, r * 2, r * 2);
  ctx.strokeRect(mid - r, mid - r, r * 2, r * 2);
  const names = { nw: '左上角', ne: '右上角', sw: '左下角', se: '右下角' };
  $('editLoupeTag').textContent = `${names[corner]} ×${zoom} (${cx}, ${cy})`;
}

function edDraw() {
  const st = $('editStage'), cv = $('editCanvas'), ctx = cv.getContext('2d');
  const bw = ed.off.width, bh = ed.off.height;
  if (!bw || !bh) return;
  const maxW = Math.max(200, st.clientWidth - 12), maxH = Math.max(200, st.clientHeight - 12);
  ed.scale = Math.min(maxW / bw, maxH / bh, 1);
  cv.width = Math.max(1, Math.round(bw * ed.scale));
  cv.height = Math.max(1, Math.round(bh * ed.scale));
  ctx.clearRect(0, 0, cv.width, cv.height);
  ctx.drawImage(ed.off, 0, 0, cv.width, cv.height);
  if (ed.crop) {
    const { x, y, w, h } = ed.crop, sx = x * ed.scale, sy = y * ed.scale, sw = w * ed.scale, sh = h * ed.scale;
    ctx.fillStyle = 'rgba(0,0,0,0.48)';
    ctx.fillRect(0, 0, cv.width, sy);
    ctx.fillRect(0, sy + sh, cv.width, cv.height - sy - sh);
    ctx.fillRect(0, sy, sx, sh);
    ctx.fillRect(sx + sw, sy, cv.width - sx - sw, sh);
    ctx.strokeStyle = '#ffffff';
    ctx.lineWidth = 2;
    ctx.setLineDash([5, 4]);
    ctx.strokeRect(sx, sy, sw, sh);
    ctx.setLineDash([]);
    ctx.fillStyle = '#155747';
    for (const [hx, hy] of [[sx, sy], [sx + sw, sy], [sx, sy + sh], [sx + sw, sy + sh]]) {
      ctx.fillRect(hx - 5, hy - 5, 10, 10);
      ctx.strokeRect(hx - 5, hy - 5, 10, 10);
    }
  }
  const outW = ed.crop ? ed.crop.w : bw, outH = ed.crop ? ed.crop.h : bh;
  $('editInfo').textContent = `原 ${ed.img.naturalWidth}×${ed.img.naturalHeight} → 现 ${outW}×${outH}` + (ed.crop ? `（裁剪 ${ed.crop.x},${ed.crop.y}）` : '');
  $('editConfirmBar').hidden = true;
  $('editActions').hidden = false;
  edDrawLoupe();
}

function edPt(e) {
  const r = $('editCanvas').getBoundingClientRect();
  return {
    x: Math.max(0, Math.min(ed.off.width, Math.round((e.clientX - r.left) / ed.scale))),
    y: Math.max(0, Math.min(ed.off.height, Math.round((e.clientY - r.top) / ed.scale))),
  };
}

function edHit(p) {
  if (!ed.crop) return null;
  const { x, y, w, h } = ed.crop, tol = Math.max(8, Math.round(12 / ed.scale));
  for (const [k, [cx, cy]] of Object.entries({ nw: [x, y], ne: [x + w, y], sw: [x, y + h], se: [x + w, y + h] })) {
    if (Math.abs(p.x - cx) <= tol && Math.abs(p.y - cy) <= tol) return k;
  }
  if (p.x >= x && p.x <= x + w && p.y >= y && p.y <= y + h) return 'move';
  return null;
}

$('editCanvas').onpointerdown = (e) => {
  if (!ed.img) return;
  $('editCanvas').setPointerCapture(e.pointerId);
  const p = edPt(e), hit = edHit(p);
  ed.drag = { mode: hit || 'new', start: p, orig: ed.crop ? { ...ed.crop } : null };
  if (!hit) ed.crop = { x: p.x, y: p.y, w: 1, h: 1 };
  ed.corner = hit && hit !== 'move' ? hit : edNearestCorner(p);
  edDraw();
};
$('editCanvas').onpointermove = (e) => {
  const p = edPt(e);
  if (!ed.drag) {
    if (ed.crop) { const h = edHit(p); if (h && h !== 'move' && ed.corner !== h) { ed.corner = h; edDrawLoupe(); } }
    return;
  }
  const W = ed.off.width, H = ed.off.height, d = ed.drag;
  if (d.mode === 'new') {
    ed.crop = { x: Math.min(d.start.x, p.x), y: Math.min(d.start.y, p.y), w: Math.max(1, Math.abs(p.x - d.start.x)), h: Math.max(1, Math.abs(p.y - d.start.y)) };
    ed.corner = edNearestCorner(p);
  } else if (d.mode === 'move') {
    ed.crop = { x: Math.max(0, Math.min(W - d.orig.w, d.orig.x + (p.x - d.start.x))), y: Math.max(0, Math.min(H - d.orig.h, d.orig.y + (p.y - d.start.y))), w: d.orig.w, h: d.orig.h };
    ed.corner = edNearestCorner(p);
  } else {
    let x1 = d.orig.x, y1 = d.orig.y, x2 = d.orig.x + d.orig.w, y2 = d.orig.y + d.orig.h;
    if (d.mode.includes('w')) x1 = Math.min(x2 - 1, p.x);
    if (d.mode.includes('e')) x2 = Math.max(x1 + 1, p.x);
    if (d.mode.includes('n')) y1 = Math.min(y2 - 1, p.y);
    if (d.mode.includes('s')) y2 = Math.max(y1 + 1, p.y);
    ed.crop = { x: x1, y: y1, w: x2 - x1, h: y2 - y1 };
    ed.corner = d.mode;
  }
  edDraw();
};
$('editCanvas').onpointerup = () => {
  if (ed.drag) { if (ed.crop && (ed.crop.w < 2 || ed.crop.h < 2)) ed.crop = null; ed.drag = null; edDraw(); }
};
function edPush(op) { ed.ops.push(op); ed.crop = null; edRenderBase(); edDraw(); }
$('edRotL').onclick = () => edPush({ op: 'rotate', deg: -90 });
$('edRotR').onclick = () => edPush({ op: 'rotate', deg: 90 });
$('edFlipH').onclick = () => edPush({ op: 'flip', axis: 'h' });
$('edFlipV').onclick = () => edPush({ op: 'flip', axis: 'v' });
$('edClearCrop').onclick = () => { ed.crop = null; edDraw(); };
$('edReset').onclick = () => { ed.ops = []; ed.crop = null; edRenderBase(); edDraw(); };

function openEditor(item, onDone) {
  ed.item = item; ed.onDone = onDone; ed.ops = []; ed.crop = null; ed.drag = null;
  $('editTitle').textContent = `编辑图片 ${padId(item.id)}`;
  $('editErr').hidden = true;
  $('editConfirmBar').hidden = true;
  $('editActions').hidden = false;
  const img = new Image();
  img.onload = () => { ed.img = img; $('editDlg').showModal(); edRenderBase(); edDraw(); };
  img.onerror = () => toast('加载原图失败', true);
  img.src = `/api/items/${item.id}/full?t=${Date.now()}`;
}
$('editCancel').onclick = () => $('editDlg').close();
$('editSave').onclick = () => {
  const ops = [...ed.ops];
  if (ed.crop) ops.push({ op: 'crop', ...ed.crop });
  if (!ops.length) { $('editErr').textContent = '尚未进行任何编辑操作'; $('editErr').hidden = false; return; }
  $('editErr').hidden = true;
  const outW = ed.crop ? ed.crop.w : ed.off.width, outH = ed.crop ? ed.crop.h : ed.off.height;
  $('editConfirmText').textContent = `确认覆盖工作区图片 ${padId(ed.item.id)}？（原 ${ed.img.naturalWidth}×${ed.img.naturalHeight} → 新 ${outW}×${outH}，源文件不受影响）`;
  $('editActions').hidden = true;
  $('editConfirmBar').hidden = false;
};
$('editConfirmBack').onclick = () => { $('editConfirmBar').hidden = true; $('editActions').hidden = false; };
$('editConfirmOk').onclick = async () => {
  if (app.busy) return;
  const ops = [...ed.ops];
  if (ed.crop) ops.push({ op: 'crop', ...ed.crop });
  app.busy = true; $('editConfirmOk').disabled = true;
  try {
    await api(`/api/items/${ed.item.id}/edit`, { body: { ops, version: app.state.version } });
    $('editDlg').close();
    toast(`已保存编辑 ${padId(ed.item.id)}`);
    if (ed.onDone) await ed.onDone();
  } catch (e) {
    $('editErr').textContent = e.message; $('editErr').hidden = false;
    $('editConfirmBar').hidden = true; $('editActions').hidden = false;
  } finally { app.busy = false; $('editConfirmOk').disabled = false; }
};

// --- Merge an existing archive into the current workspace ---
const mergeFlow = (() => {
  const dlg = $('mergeDlg');
  const pageSize = 6;
  const storageKey = 'imagesorter.merge';
  let url, phase, summary, offset, groups, changes, busy;
  const visible = (id, show) => { $(id).hidden = !show; };
  const text = (id, value) => { $(id).textContent = value; };
  const category = name => name || '待分类';
  const source = side => side === 'target' ? '当前工作区' : '来源';
  const node = (tag, value, cls = '') => {
    const n = document.createElement(tag);
    n.className = cls;
    n.textContent = value;
    return n;
  };

  function remember(id) {
    try {
      if (id) sessionStorage.setItem(storageKey, JSON.stringify({id, changes: [...changes]}));
      else sessionStorage.removeItem(storageKey);
    } catch { /* Storage may be unavailable in a private window. */ }
  }

  function error(message = '') {
    text('mergeError', message);
    visible('mergeError', !!message);
  }

  function stage(next) {
    phase = next;
    const ready = phase === 'ready', done = phase === 'done';
    const running = phase === 'merging' || phase === 'scanning';
    text('mergeTitle', {scanning:'正在扫描文件夹', ready:'合并预览', merging:'正在合并文件夹',
      done:'合并完成', error:'合并未完成'}[phase]);
    text('mergePhase', done ? '3 / 3 · 完成' : phase === 'scanning' ? '1 / 3 · 扫描' :
      ready ? '2 / 3 · 选择保留项' : phase === 'merging' ? '3 / 3 · 移动文件' : '请检查');
    visible('mergeProgress', running);
    visible('mergeSummary', ready || done);
    visible('mergeReview', ready);
    visible('mergeStart', ready);
    visible('mergeResult', done);
    visible('mergeGallery', done);
    visible('mergeUndo', false);
    $('mergeClean').disabled = true;
    visible('mergeRetry', false);
    visible('mergeClose', phase !== 'merging');
    text('mergeClose', ready || phase === 'scanning' ? '取消' : '关闭');
    text('mergeEffect', '');
    if (!ready) $('mergeGroups').replaceChildren();
    $('mergeContent').scrollTop = 0;
  }

  function progress(p) {
    const bar = $('mergeProgress').querySelector('progress');
    const total = p.total || 0;
    bar.max = total || 1;
    if (total) bar.value = p.checking || p.moved || 0;
    else bar.removeAttribute('value');
    $('mergeProgress').querySelector('p').textContent = (phase === 'scanning'
      ? `已扫描 ${p.scanned || 0} 个文件 · ${source(p.side)}`
      : p.checking ? `正在核对文件 ${p.checking} / ${total}`
      : `已移动 ${p.moved || 0} / ${total} · 新增 ${p.added || 0} · 回收 ${p.recycled || 0}`
    ) + '　' + (p.current_path || '');
  }

  function describe(s) {
    const donorLabel = {legacy: '旧版整理结果', workspace: '来源工作区', plain: '普通图片文件夹'}[s.donor_type] || '来源目录';
    text('mergePaths', donorLabel + '　' + s.donor_dir +
      '\n当前工作区　' + app.state.workspace);
    const mapping = s.mapping.map(m => `${m.source || '无分类'} → ${category(m.category)}（${m.count} 张，${!m.category ? '待分类' : m.existing ? '复用' : '保留时新建'}）`);
    const unique = Object.entries(s.nonduplicate_by_category).map(([k,n]) => category(k) + ' ' + n + ' 张');
    $('mergeMap').querySelector('div').textContent = [...mapping,
      '非重复来源图片 ' + s.nonduplicate_count + ' 张　' + unique.join('、')].join('\n');
    const issues = $('mergeIssues');
    const counts = s.counts;
    issues.querySelector('summary').textContent = `跳过 ${s.skipped_count} 项（缺失 ${counts.missing || 0}，不支持 ${counts.unsupported || 0}，损坏 ${counts.error || 0}） · 提示 ${s.warnings.length} 条`;
    issues.querySelector('div').textContent = [...s.skipped.map(i =>
      `${source(i.side)} / ${i.path}　${i.reason}`), ...s.warnings].join('\n') || '无异常';
  }

  // Only overrides are retained between pages. Apply their deltas to server totals.
  function totals() {
    const s = summary;
    let added = s.added;
    const counts = new Map(Object.entries(s.added_by_category));
    if (phase === 'ready') {
      for (const {from, to} of changes.values()) {
        for (const [candidate, step] of [[from, -1], [to, 1]]) {
          if (candidate.side !== 'donor') continue;
          added += step;
          counts.set(candidate.category, (counts.get(candidate.category) || 0) + step);
        }
      }
    }
    const names = [...new Set(s.mapping.filter(m => !m.existing && m.category && counts.get(m.category) > 0)
      .map(m => m.category))];
    const donorTrash = s.donor_count - added;
    const targetTrash = s.recycled - donorTrash;
    const done = phase === 'done';
    $('mergeStats').replaceChildren(statBox(s.target_count, '合并前 · 当前有效图片'), statBox(s.donor_count, '来源有效图片'),
      statBox(s.group_count, '完全重复组'), statBox(added, done ? '已新增' : '将新增'),
      statBox(s.recycled, done ? '已回收' : '将回收'), statBox(s.unique_count, '去重后图片'));
    text('mergeCategories', (done ? '已新建分类' : '将新建分类') + '　' + (names.join('、') || '无'));
    text('mergeEffect', `新增 ${added} 张　回收 ${s.recycled} 张（当前 ${targetTrash}，来源 ${donorTrash}）`);
    return {added, donorTrash, targetTrash, names};
  }

  function renderGroups() {
    const total = summary.group_count;
    text('mergeHeading', total ? `完全重复 · 已选定 ${total} / ${total} 组（手动改选 ${changes.size} 组）` : '未发现完全重复图片');
    visible('mergeReset', !!total);
    visible('mergeHint', !!total);
    visible('mergePages', total > pageSize);
    $('mergePrev').disabled = !offset;
    $('mergeNext').disabled = offset + pageSize >= total;
    text('mergePage', `${offset / pageSize + 1} / ${Math.ceil(total / pageSize)}`);
    $('mergeGroups').replaceChildren(...groups.map((g, index) => {
      const set = node('fieldset', '', 'merge-set');
      const choices = node('div', '', 'merge-options');
      set.append(node('legend', `第 ${offset + index + 1} 组 · ${g.candidates.length} 份`), choices);
      const best = g.candidates.find(c => c.recommended);
      for (const c of g.candidates) {
        const label = node('label', '', 'merge-choice');
        const image = document.createElement('img');
        image.loading = 'lazy';
        image.src = c.thumb_url;
        image.alt = '候选缩略图';
        const detail = node('span', '', 'small');
        const badge = source(c.side) + (c.item_id ? ' ' + padId(c.item_id) : '');
        detail.append(node('span', badge, 'pill ' + c.side));
        if (c.recommended) detail.append(node('strong', '　推荐'));
        detail.append(node('span', c.path, 'block'), node('span', category(c.category) + ' · ' +
          (c.taken_at || '时间未知'), 'block muted'), node('span', c.format + ' · ' + fmtBytes(c.size_bytes), 'block muted'));
        const radio = document.createElement('input');
        radio.type = 'radio';
        radio.name = 'keep-' + g.group_id;
        radio.checked = (changes.get(g.group_id)?.to.candidate_id || g.recommended) === c.candidate_id;
        radio.onchange = () => {
          const info = ({side, category, candidate_id}) => ({side, category, candidate_id});
          if (c.recommended) changes.delete(g.group_id);
          else changes.set(g.group_id, {from: info(best), to: info(c)});
          remember(url.split('/').pop());
          totals();
          text('mergeHeading', `完全重复 · 已选定 ${total} / ${total} 组（手动改选 ${changes.size} 组）`);
        };
        detail.append(radio, '保留这份');
        label.append(image, detail);
        choices.append(label);
      }
      return set;
    }));
    totals();
  }

  async function page(start, scroll = true) {
    const result = await api(url + '/groups?offset=' + start + '&limit=' + pageSize);
    groups = result.groups;
    offset = start;
    renderGroups();
    if (scroll) $('mergeReview').scrollIntoView({block:'start'});
  }

  async function poll(requestUrl = url) {
    if (!dlg.open || requestUrl !== url) return;
    visible('mergeRetry', false);
    error();
    try {
      const job = await api(url);
      if (!dlg.open || requestUrl !== url || phase === 'cancelled') return;
      if (job.phase === 'cancelled') return close();
      if (phase !== job.phase) stage(job.phase);
      if (phase === 'scanning' || phase === 'merging') {
        progress(job.progress);
        setTimeout(() => poll(requestUrl), 350);
        return;
      }
      if (phase === 'error') {
        remember(null);
        error(job.error);
        return;
      }
      summary = job.summary;
      describe(summary);
      if (phase === 'ready') {
        $('mergeStart').disabled = true;
        await page(0, false);
        $('mergeStart').disabled = !summary.donor_count && !summary.recycled;
      } else if (phase === 'done') {
        app.picVer = Date.now();
        app.galPage = 1;
        $('galQuery').value = '';
        $('galCat').value = '__all__';
        $('galSort').value = 'time_asc';
        await switchView(app.view);
        totals();
        visible('mergeUndo', job.can_undo);
        const notePrefix = summary.donor_type === 'legacy'
          ? '旧版索引保留为历史快照。'
          : summary.donor_type === 'plain'
          ? '未合并的隐藏文件与不支持格式已保留在原处。'
          : '来源工作区的图片记录已同步。';
        text('mergeNote', notePrefix + '空文件夹默认保留，清理后撤销合并可重建。');
        cleanLabel(summary.empty_count);
      }
    } catch (e) {
      error(e.message);
      visible('mergeRetry', true);
      visible('mergeClose', true);
    }
  }

  function cleanLabel(n) {
    text('mergeClean', n ? `清理旧文件区空文件夹（${n} 个）` : '没有需要清理的空文件夹');
    $('mergeClean').disabled = !n;
  }

  function close() {
    remember(null);
    phase = 'cancelled';
    dlg.close();
    $('mergeGroups').replaceChildren();
  }

  function open(id, saved = []) {
    changes = new Map(saved);
    url = '/api/merge/jobs/' + id;
    remember(id);
    stage('scanning');
    progress({});
    text('mergeCleanStatus', '');
    $('mergeMap').open = $('mergeIssues').open = false;
    dlg.showModal();
    poll();
  }

  function bind(id, work) {
    $(id).onclick = async () => {
      if (busy) return;
      busy = true;
      error();
      const content = $('mergeContent');
      content.inert = true;
      try { await work(); }
      catch (e) { error(e.message); }
      finally { busy = false; content.inert = false; }
    };
  }

  $('navMerge').onclick = () => pickFolder($('navMerge'), '选择要合并进来的文件夹', '', false, async donor_dir => {
    try {
      $('navMerge').disabled = true;
      const job = await api('/api/merge/scan', {body: {donor_dir}});
      open(job.job_id);
    } catch (e) { toast(e.message, true); }
    finally { $('navMerge').disabled = false; }
  });
  bind('mergePrev', () => page(offset - pageSize));
  bind('mergeNext', () => page(offset + pageSize));
  bind('mergeReset', () => { changes.clear(); remember(url.split('/').pop()); renderGroups(); });
  bind('mergeRetry', poll);
  bind('mergeClose', async () => {
    if (phase === 'ready' || phase === 'scanning') {
      try { await api(url + '/cancel', {body:{}}); }
      catch (e) { if ($('mergeRetry').hidden) throw e; }
    }
    close();
  });
  dlg.oncancel = e => { e.preventDefault(); if (!$('mergeClose').hidden) $('mergeClose').click(); };
  bind('mergeStart', async () => {
    const {added, donorTrash, targetTrash, names} = totals();
    const msg = [
      '来源　' + summary.donor_dir, '并入　' + app.state.workspace,
      `将移动 ${added} 张来源图片到当前工作区，包括非重复图片和选中的来源副本。`,
      `其余 ${summary.recycled} 张重复副本进入各自回收站（当前 ${targetTrash} 张，来源 ${donorTrash} 张）。`,
      '新建分类　' + (names.join('、') || '无'),
      summary.donor_type === 'legacy'
        ? '旧版 _索引 不会更新，仅保留为历史快照。'
        : summary.donor_type === 'plain'
        ? '普通图片文件夹的可见图片将全部进入「待分类」，落选重复项进来源 _删除回收站，隐藏文件与不支持格式保留原处。'
        : '来源工作区的数据库会同步更新。',
      '不永久删除文件，不移动其他文件。完成后可撤销本次合并。'
    ].join('\n');
    if (!await showConfirm(msg, '确认合并', true)) return;
    const selections = Object.fromEntries([...changes].map(([key, value]) => [key, value.to.candidate_id]));
    $('mergeStart').disabled = true;
    try {
      await api(url + '/execute', {body:{version:summary.version, selections}});
      stage('merging');
      progress({});
      await poll();
    } catch (e) {
      $('mergeStart').disabled = false;
      visible('mergeRetry', true);
      throw e;
    }
  });
  bind('mergeClean', async () => {
    const {remaining, paths} = await api(url + '/empty-dirs');
    cleanLabel(remaining);
    if (!remaining || !paths.length || !await showConfirm(`${summary.donor_dir}\n只移除该来源下的 ${remaining} 个空文件夹，不动任何文件、来源根目录、内部目录或链接。撤销合并时将重建这些目录。`, '确认清理', true, paths)) return;
    const result = await api(url + '/cleanup-empty-dirs', {body:{}});
    cleanLabel(result.remaining);
    text('mergeCleanStatus', ` 已清理 ${result.removed} 个，剩余 ${result.remaining} 个。`);
  });
  bind('mergeUndo', async () => {
    if (!await showConfirm('将恢复双方图片、分类和已清理的目录。确认撤销本次合并？', '确认撤销')) return;
    await api('/api/undo', {body:{version:summary.version}});
    close();
    app.picVer = Date.now();
    await switchView(app.view);
    toast('已撤销合并，来源文件和目录已恢复');
  });
  bind('mergeGallery', async () => { close(); await switchView('gallery'); });

  function resume() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(storageKey));
      if (saved && /^[a-f0-9]{32}$/.test(saved.id)) open(saved.id, saved.changes);
    } catch { remember(null); }
  }
  return {resume};
})();

// --- Bootstrap ---
function trackPage() {
  let timer;
  let body;
  function register() {
    const client_id = window.crypto?.randomUUID?.() || Date.now() + '-' + Math.random().toString(36).slice(2);
    body = {client_id};
    api('/api/client/register', {body}).catch(() => {});
    timer = setInterval(() => api('/api/client/heartbeat', {body}).catch(() => {}), 5000);
  }
  window.addEventListener('pagehide', () => {
    clearInterval(timer);
    const url = '/api/client/bye';
    const blob = new Blob([JSON.stringify(body)], {type: 'application/json'});
    if (!navigator.sendBeacon?.(url, blob)) {
      fetch(url, {method: 'POST', body: blob, keepalive: true}).catch(() => {});
    }
  });
  window.addEventListener('pageshow', e => { if (e.persisted) register(); });
  register();
}

(async function init() {
  trackPage();
  try {
    await refreshState();
    await switchView(app.state.has_workspace ? 'workspace' : 'home');
    if (app.state.has_workspace) mergeFlow.resume();
  } catch (e) {
    toast(e.message, true);
  }
})();
