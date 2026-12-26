/* 智能分拣上位机 —— 4×7 分拣大屏公共渲染脚本 (/run 与视觉页「大屏」共用，无外部依赖) */
(function (global) {
  'use strict';

  var SN = { standby: '待机', running: '运行中', finished: '已完成', error: '异常' };
  var DEFAULT_IDS = { total: 'scrTotal', state: 'scrState', grid: 'scrGrid' };
  var lastSigs = Object.create(null);

  function esc(s) {
    return String(s === undefined || s === null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function resolveIds(ids) {
    var src = ids || {};
    return {
      total: src.total || DEFAULT_IDS.total,
      state: src.state || DEFAULT_IDS.state,
      grid: src.grid || DEFAULT_IDS.grid
    };
  }

  function imgErr(el) {
    if (!el) return;
    el.style.display = 'none';
    if (el.nextElementSibling) el.nextElementSibling.style.display = 'inline';
  }

  function reset(ids) {
    var cfg = resolveIds(ids);
    delete lastSigs[cfg.grid];
  }

  function render(d, ids) {
    var cfg = resolveIds(ids);
    var data = d || {};
    var st = data.state || (data.running ? 'running' : 'standby');

    var totalEl = document.getElementById(cfg.total);
    if (totalEl) totalEl.innerText = '总计 ' + (data.total_done || 0) + ' 件';

    var stateEl = document.getElementById(cfg.state);
    if (stateEl) stateEl.innerText = SN[st] || st;

    var gridEl = document.getElementById(cfg.grid);
    if (!gridEl) return;

    var slots = data.slots || {};
    var imgs = data.slot_images || {};
    var runId = data.run_id == null ? 0 : data.run_id;
    var activeSlot = 0;
    if (st === 'running') {
      var items = data.items || [];
      for (var i = items.length - 1; i >= 0; i--) {
        if (items[i] && items[i].result == 'ok') {
          var sl = Number(items[i].slot);
          if (sl >= 1 && sl <= 6) { activeSlot = sl; break; }
        }
      }
    }

    var sig = JSON.stringify([st, runId, slots, imgs, activeSlot]);
    if (sig === lastSigs[cfg.grid]) return;
    lastSigs[cfg.grid] = sig;

    var seqRow = '<div class="scr-cell row-hdr">序号</div>';
    var nameRow = '<div class="scr-cell row-hdr">名称</div>';
    var imgRow = '<div class="scr-cell row-hdr">图片</div>';
    var qtyRow = '<div class="scr-cell row-hdr">数量</div>';

    for (var s = 1; s <= 6; s++) {
      var k = String(s);
      var info = slots[k];
      var ac = (s === activeSlot) ? ' active-col' : '';
      seqRow += '<div class="scr-cell c-seq' + ac + '">' + (info ? s : '-') + '</div>';
      nameRow += '<div class="scr-cell c-name' + (info ? '' : ' empty') + ac + '">' +
        esc(info && info.label ? info.label : '空') + '</div>';
      var ver = imgs[k];
      if (ver !== undefined && ver !== null) {
        var url = '/api/run/slot_image?slot=' + s + '&v=' + encodeURIComponent(runId + '-' + ver);
        imgRow += '<div class="scr-cell c-img' + ac + '"><img src="' + url +
          '" alt="" onerror="window.ISScreenGrid&&window.ISScreenGrid.imgErr(this)">' +
          '<span class="no-img" style="display:none">无图</span></div>';
      } else {
        imgRow += '<div class="scr-cell c-img' + ac + '"><span class="no-img">无图</span></div>';
      }
      var cnt = info ? Number(info.count || 0) : 0;
      qtyRow += '<div class="scr-cell c-qty' + (cnt > 0 ? ' has' : '') + ac + '">' + cnt + '</div>';
    }
    gridEl.innerHTML = seqRow + nameRow + imgRow + qtyRow;
  }

  global.ISScreenGrid = { render: render, reset: reset, imgErr: imgErr };
})(window);
