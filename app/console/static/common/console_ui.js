/* 运营控制台公共前端交互组件库（window.ConsoleUI）
 * 提供非阻塞 Toast、统一深色确认弹窗、密文密码弹窗（含强密码生成）、一键复制与 Esc 绑定，
 * 彻底替代原生阻塞式 alert() / confirm() / prompt()。
 */
(() => {
  'use strict';

  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  const ICONS = { ok: '✓', warn: '!', err: '✕', info: 'i' };

  function ensureToastWrap() {
    let wrap = document.querySelector('.c-toast-wrap');
    if (!wrap) {
      wrap = document.createElement('div');
      wrap.className = 'c-toast-wrap';
      wrap.setAttribute('aria-live', 'polite');
      document.body.appendChild(wrap);
    }
    return wrap;
  }

  function toast(msg, type = 'info', duration = 3200) {
    if (!msg) return;
    const t = typeof type === 'boolean' ? (type ? 'err' : 'ok') : (type || 'info');
    const wrap = ensureToastWrap();
    const el = document.createElement('div');
    el.className = 'c-toast ' + t;
    el.innerHTML = `<span class="c-toast-ico">${ICONS[t] || ICONS.info}</span><span>${esc(msg)}</span>`;
    wrap.appendChild(el);
    requestAnimationFrame(() => el.classList.add('show'));
    let closed = false;
    const close = () => {
      if (closed) return;
      closed = true;
      el.classList.remove('show');
      setTimeout(() => { try { el.remove(); } catch (e) {} }, 220);
    };
    el.addEventListener('click', close);
    setTimeout(close, Math.max(1200, Number(duration) || 3200));
  }

  function genPassword(len = 12) {
    const sets = [
      'ABCDEFGHJKLMNPQRSTUVWXYZ',
      'abcdefghijkmnopqrstuvwxyz',
      '23456789',
      '!@#$%&*',
    ];
    const all = sets.join('');
    const rand = (max) => {
      if (window.crypto && crypto.getRandomValues) {
        const buf = new Uint32Array(1);
        crypto.getRandomValues(buf);
        return buf[0] % max;
      }
      return Math.floor(Math.random() * max);
    };
    const chars = sets.map((s) => s[rand(s.length)]);
    while (chars.length < Math.max(8, len)) chars.push(all[rand(all.length)]);
    for (let i = chars.length - 1; i > 0; i--) {
      const j = rand(i + 1);
      const tmp = chars[i]; chars[i] = chars[j]; chars[j] = tmp;
    }
    return chars.join('');
  }

  async function copyText(text, label = '内容') {
    const val = String(text == null ? '' : text).trim();
    if (!val) return false;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(val);
      } else {
        const ta = document.createElement('textarea');
        ta.value = val;
        ta.style.cssText = 'position:fixed;opacity:0;pointer-events:none';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        ta.remove();
      }
      toast(`已复制${label}：${val.length > 28 ? val.slice(0, 28) + '…' : val}`, 'ok', 2000);
      return true;
    } catch (e) {
      toast('复制失败，请手动选中复制', 'warn', 2400);
      return false;
    }
  }

  function confirmDialog(opts) {
    const o = typeof opts === 'string' ? { message: opts } : (opts || {});
    return new Promise((resolve) => {
      const mask = document.createElement('div');
      mask.className = 'c-modal-mask';
      const danger = !!o.danger;
      mask.innerHTML = `
        <div class="c-modal" role="dialog" aria-modal="true">
          <div class="c-modal-hd">
            <h3>${esc(o.title || (danger ? '危险操作确认' : '请确认'))}</h3>
            <button type="button" class="c-modal-x" aria-label="关闭">×</button>
          </div>
          <div class="c-modal-bd">
            <div>${esc(o.message || '').replace(/\n/g, '<br>')}</div>
            ${o.detail ? `<div class="c-modal-detail${danger ? ' danger' : ''}">${esc(o.detail)}</div>` : ''}
          </div>
          <div class="c-modal-ft">
            <button type="button" class="c-btn c-cancel">${esc(o.cancelText || '取消')}</button>
            <button type="button" class="c-btn ${danger ? 'danger' : 'primary'} c-ok">${esc(o.confirmText || '确认')}</button>
          </div>
        </div>`;
      const finish = (val) => {
        document.removeEventListener('keydown', onKey);
        try { mask.remove(); } catch (e) {}
        resolve(val);
      };
      const onKey = (e) => {
        if (e.key === 'Escape') { e.preventDefault(); finish(false); }
        else if (e.key === 'Enter' && !danger) { e.preventDefault(); finish(true); }
      };
      mask.addEventListener('click', (e) => { if (e.target === mask) finish(false); });
      mask.querySelector('.c-modal-x').addEventListener('click', () => finish(false));
      mask.querySelector('.c-cancel').addEventListener('click', () => finish(false));
      mask.querySelector('.c-ok').addEventListener('click', () => finish(true));
      document.addEventListener('keydown', onKey);
      document.body.appendChild(mask);
      setTimeout(() => {
        try { (danger ? mask.querySelector('.c-cancel') : mask.querySelector('.c-ok')).focus(); } catch (e) {}
      }, 15);
    });
  }

  function passwordDialog(opts) {
    const o = opts || {};
    const requireOld = !!o.requireOld;
    const showGenerator = !!o.showGenerator;
    const minLen = Number(o.minLen || 8);
    return new Promise((resolve) => {
      const mask = document.createElement('div');
      mask.className = 'c-modal-mask';
      const pwRow = (id, label, placeholder, ac) => `
        <label class="c-field">${esc(label)}
          <span class="c-pw-wrap">
            <input id="${id}" type="password" autocomplete="${ac}" placeholder="${esc(placeholder)}">
            <button type="button" class="c-pw-eye" data-eye="${id}" title="显示/隐藏密码" aria-label="显示/隐藏密码">👁</button>
          </span>
        </label>`;
      mask.innerHTML = `
        <div class="c-modal" role="dialog" aria-modal="true">
          <div class="c-modal-hd">
            <h3>${esc(o.title || '设置密码')}</h3>
            <button type="button" class="c-modal-x" aria-label="关闭">×</button>
          </div>
          <form class="c-modal-bd" novalidate>
            ${o.subtitle ? `<div style="font-size:12px;color:var(--dim2)">${esc(o.subtitle)}</div>` : ''}
            ${requireOld ? pwRow('c-pw-old', '当前密码', '请输入当前登录密码', 'current-password') : ''}
            ${pwRow('c-pw-new', o.newLabel || '新密码', `不少于 ${minLen} 位`, 'new-password')}
            ${requireOld ? pwRow('c-pw-cfm', '确认新密码', '请再次输入新密码', 'new-password') : ''}
            ${showGenerator ? `
              <div class="c-pw-tools">
                <button type="button" class="c-btn sm c-gen">生成随机强密码</button>
                <button type="button" class="c-btn sm c-copy-pw" style="display:none">复制新密码</button>
              </div>` : ''}
            <div class="c-err-line" id="c-pw-err"></div>
          </form>
          <div class="c-modal-ft">
            <button type="button" class="c-btn c-cancel">取消</button>
            <button type="button" class="c-btn primary c-ok">${esc(o.confirmText || '确认保存')}</button>
          </div>
        </div>`;

      const errEl = mask.querySelector('#c-pw-err');
      const oldInp = mask.querySelector('#c-pw-old');
      const newInp = mask.querySelector('#c-pw-new');
      const cfmInp = mask.querySelector('#c-pw-cfm');
      const copyBtn = mask.querySelector('.c-copy-pw');

      const finish = (val) => {
        document.removeEventListener('keydown', onKey);
        try { mask.remove(); } catch (e) {}
        resolve(val);
      };
      const submit = () => {
        errEl.textContent = '';
        const oldVal = oldInp ? oldInp.value : '';
        const newVal = newInp ? newInp.value : '';
        if (requireOld && !oldVal) { errEl.textContent = '请输入当前密码'; oldInp.focus(); return; }
        if (newVal.length < minLen) { errEl.textContent = `新密码长度不能少于 ${minLen} 位`; newInp.focus(); return; }
        if (cfmInp && newVal !== cfmInp.value) { errEl.textContent = '两次输入的新密码不一致'; cfmInp.focus(); return; }
        finish({ oldPassword: oldVal, newPassword: newVal });
      };
      const onKey = (e) => {
        if (e.key === 'Escape') { e.preventDefault(); finish(null); }
      };

      mask.addEventListener('click', (e) => {
        if (e.target === mask) { finish(null); return; }
        const eye = e.target.closest('[data-eye]');
        if (eye) {
          const inp = mask.querySelector('#' + eye.dataset.eye);
          if (inp) {
            const show = inp.type === 'password';
            inp.type = show ? 'text' : 'password';
            eye.textContent = show ? '🙈' : '👁';
          }
        }
      });
      if (showGenerator) {
        mask.querySelector('.c-gen').addEventListener('click', () => {
          const p = genPassword(12);
          newInp.value = p;
          newInp.type = 'text';
          const eye = mask.querySelector('[data-eye="c-pw-new"]');
          if (eye) eye.textContent = '🙈';
          if (copyBtn) copyBtn.style.display = 'inline-flex';
          copyText(p, '新密码');
        });
        if (copyBtn) {
          copyBtn.addEventListener('click', () => copyText(newInp.value, '新密码'));
        }
      }
      mask.querySelector('form').addEventListener('submit', (e) => { e.preventDefault(); submit(); });
      mask.querySelector('.c-modal-x').addEventListener('click', () => finish(null));
      mask.querySelector('.c-cancel').addEventListener('click', () => finish(null));
      mask.querySelector('.c-ok').addEventListener('click', submit);
      document.addEventListener('keydown', onKey);
      document.body.appendChild(mask);
      setTimeout(() => { try { (oldInp || newInp).focus(); } catch (e) {} }, 20);
    });
  }

  function bindModalEsc(isOpenFn, closeFn) {
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && !document.querySelector('.c-modal-mask') && isOpenFn()) {
        e.preventDefault();
        closeFn();
      }
    });
  }

  function formatRoiPct(raw) {
    const s = String(raw == null ? '' : raw).trim();
    if (!s) return { text: '', warn: false };
    const n = Number(s);
    if (!Number.isFinite(n) || n < 0) return { text: '无效数值', warn: true };
    if (n > 5) return { text: '需填小数(如 0.73)', warn: true };
    return { text: `= ${(n * 100).toFixed(1)}%`, warn: false };
  }

  // 全局委托：凡带 data-copy 属性的元素点击即一键复制
  document.addEventListener('click', (e) => {
    const el = e.target.closest('[data-copy]');
    if (!el) return;
    e.stopPropagation();
    copyText(el.dataset.copy, el.dataset.copyLabel || '内容');
  });

  window.ConsoleUI = {
    esc,
    toast,
    genPassword,
    copyText,
    confirmDialog,
    passwordDialog,
    bindModalEsc,
    formatRoiPct,
  };
})();
