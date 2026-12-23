(() => {
  'use strict';

  // Ícone Lucide (mesma marcação do helper Jinja icon()) para HTML gerado em JS.
  // Nomes precisam constar em src/static/icon-map.json.
  window.appIcon = function appIcon(name, extraClass = '') {
    const sprite = document.querySelector('meta[name="icon-sprite"]')?.content || '';
    const safe = String(name).replace(/[^a-z0-9-]/g, '');
    const extra = String(extraClass).replace(/[^\w -]/g, '');
    const href = sprite.replace(/["<>]/g, '');
    const svg = href
      ? `<svg class="icon" aria-hidden="true" focusable="false"><use href="${href}#${safe}"></use></svg>`
      : '';
    const classes = `lucide lucide-${safe} ${extra}`.trim();
    return `<i class="${classes}" aria-hidden="true">${svg}</i>`;
  };

  // Tab: o navegador considera visível um campo que está atrás das barras fixas
  // (rodapé, botões do formulário, faixa do paciente) e não rola a página.
  function coveringBars(field) {
    const middle = window.innerHeight / 2;
    let top = 0;
    let bottom = window.innerHeight;
    document.querySelectorAll('.main-content *, .main-footer').forEach((element) => {
      if (element.contains(field)) return;
      const position = getComputedStyle(element).position;
      if (position !== 'fixed' && position !== 'sticky') return;
      const box = element.getBoundingClientRect();
      const target = field.getBoundingClientRect();
      const sameColumn = box.width && box.height && box.left < target.right && box.right > target.left;
      if (!sameColumn || box.bottom <= 0 || box.top >= window.innerHeight) return;
      if (box.top < middle && box.bottom < middle) top = Math.max(top, box.bottom);
      else if (box.top > middle) bottom = Math.min(bottom, box.top);
    });
    return { top, bottom };
  }

  function revealFocusedField(field) {
    if (!field || field === document.body || !field.isConnected) return;
    if (field.closest('.modal, .sidebar, .main-footer')) return;
    for (let bar = field; bar && bar !== document.body; bar = bar.parentElement) {
      if (['fixed', 'sticky'].includes(getComputedStyle(bar).position)) return; // já está sempre à vista
    }
    const margin = 16;
    const { top, bottom } = coveringBars(field);
    // Em marcações, o que importa ver é o cartão inteiro com o texto.
    const shown = field.matches('input[type="checkbox"], input[type="radio"]')
      ? field.closest('label') || field : field;
    const box = shown.getBoundingClientRect();
    let shift = 0;
    if (box.top < top + margin || box.height > bottom - top - 2 * margin) shift = box.top - top - margin;
    else if (box.bottom > bottom - margin) shift = box.bottom - bottom + margin;
    if (Math.abs(shift) > 1) window.scrollBy({ top: shift, behavior: 'instant' });
  }

  let tabPressed = false;
  document.addEventListener('keydown', (event) => { tabPressed = event.key === 'Tab'; }, true);
  document.addEventListener('pointerdown', () => { tabPressed = false; }, true);
  document.addEventListener('focusin', (event) => {
    // Também com Tab mantido pressionado; espera a rolagem do próprio navegador.
    if (tabPressed) requestAnimationFrame(() => revealFocusedField(event.target));
  });

  const DESKTOP_BREAKPOINT = 768;
  const SIDEBAR_KEY = 'sidebarPinned';

  function initializeShell() {
    const body = document.body;
    const sidebar = document.getElementById('appSidebar');
    const menuToggle = document.getElementById('menuToggle');
    const pinToggle = document.getElementById('sidebarPinToggle');
    const backdrop = document.getElementById('sidebarBackdrop');

    const isDesktop = () => window.innerWidth > DESKTOP_BREAKPOINT;

    function updatePinButton(expanded) {
      if (!pinToggle) return;
      pinToggle.setAttribute('aria-pressed', expanded ? 'true' : 'false');
      pinToggle.setAttribute('aria-label', expanded ? 'Recolher menu' : 'Expandir menu');
      pinToggle.title = expanded ? 'Recolher menu' : 'Expandir menu';
      // O ícone (chevrons esquerda/direita) é alternado via CSS por body.sidebar-collapsed.
    }

    function setDesktopExpanded(expanded, persist = true) {
      body.classList.toggle('sidebar-pinned', expanded);
      body.classList.toggle('sidebar-collapsed', !expanded);
      if (persist) localStorage.setItem(SIDEBAR_KEY, expanded ? '1' : '0');
      updatePinButton(expanded);
    }

    function setMobileOpen(open) {
      if (!sidebar || isDesktop()) return;
      sidebar.classList.toggle('active', open);
      backdrop?.classList.toggle('active', open);
      body.classList.toggle('sidebar-mobile-open', open);
      menuToggle?.setAttribute('aria-expanded', open ? 'true' : 'false');
      sidebar.setAttribute('aria-hidden', open ? 'false' : 'true');
    }

    const storedState = localStorage.getItem(SIDEBAR_KEY);
    setDesktopExpanded(storedState === null ? true : storedState === '1', false);
    if (!isDesktop() && sidebar) sidebar.setAttribute('aria-hidden', 'true');

    pinToggle?.addEventListener('click', () => {
      setDesktopExpanded(!body.classList.contains('sidebar-pinned'));
    });

    menuToggle?.addEventListener('click', () => {
      setMobileOpen(!sidebar?.classList.contains('active'));
    });

    backdrop?.addEventListener('click', () => setMobileOpen(false));
    sidebar?.querySelectorAll('a').forEach((link) => {
      link.addEventListener('click', () => setMobileOpen(false));
    });

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') setMobileOpen(false);
    });

    window.addEventListener('resize', () => {
      if (isDesktop()) {
        sidebar?.classList.remove('active');
        backdrop?.classList.remove('active');
        body.classList.remove('sidebar-mobile-open');
        sidebar?.removeAttribute('aria-hidden');
        menuToggle?.setAttribute('aria-expanded', 'false');
      } else if (sidebar && !sidebar.classList.contains('active')) {
        sidebar.setAttribute('aria-hidden', 'true');
      }
    });

    const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content;
    function ensureCsrfInputs(root = document) {
      if (!csrfToken) return;
      root.querySelectorAll('form[method="POST"], form[method="post"]').forEach((form) => {
        if (form.querySelector('input[name="csrf_token"]')) return;
        const input = document.createElement('input');
        input.type = 'hidden';
        input.name = 'csrf_token';
        input.value = csrfToken;
        form.appendChild(input);
      });
    }
    ensureCsrfInputs();
    // Conteúdo trocado pelo HTMX também recebe o token nos formulários POST.
    document.addEventListener('htmx:afterSettle', (event) => {
      ensureCsrfInputs(event.target instanceof Element ? event.target : document);
    });

    // Ações declarativas (sem onclick/onsubmit inline, compatível com CSP).
    document.addEventListener('click', (event) => {
      const shutdown = event.target.closest('[data-action="shutdown"]');
      if (shutdown) {
        window.shutdownServer?.(shutdown);
        return;
      }
      const toggle = event.target.closest('[data-toggle-panel]');
      if (toggle) {
        const panel = document.getElementById(toggle.dataset.togglePanel);
        if (panel) {
          panel.hidden = !panel.hidden;
          toggle.setAttribute('aria-expanded', panel.hidden ? 'false' : 'true');
        }
      }
    });
    document.addEventListener('submit', (event) => {
      const form = event.target.closest('form[data-confirm]');
      if (form && !window.confirm(form.dataset.confirm)) {
        event.preventDefault();
        event.stopImmediatePropagation();
      }
    }, true);

    document.querySelectorAll('.message').forEach((message) => {
      window.setTimeout(() => {
        message.classList.add('is-hiding');
        window.setTimeout(() => message.remove(), 250);
      }, 5000);
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initializeShell, { once: true });
  } else {
    initializeShell();
  }
})();
