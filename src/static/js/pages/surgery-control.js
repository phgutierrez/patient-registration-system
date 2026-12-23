// Controle de cirurgias: abre o dia clicado em um modal e imprime os relatórios.
(function () {
  'use strict';

  const MODAL_ID = 'scDayModal';
  const BODY_ID = 'scDayModalBody';

  function loadingMessage() {
    const text = document.createElement('p');
    text.className = 'sc-empty-inline';
    text.setAttribute('role', 'status');
    text.textContent = 'Carregando o dia…';
    return text;
  }

  // -- opções do relatório ------------------------------------------------
  // Só a escolha de colunas fica no navegador; filtros e pacientes, nunca.
  const COLUMNS_KEY = 'scReportColumns';

  function updateCount(group) {
    const checked = group.querySelectorAll('input[type="checkbox"]:checked').length;
    const count = group.querySelector('[data-sc-count]');
    count.textContent = checked || !count.dataset.empty ? `(${checked})` : count.dataset.empty;
  }

  function columnBoxes(root = document) {
    return [...root.querySelectorAll('[data-sc-columns] input[name="col"]')];
  }

  function saveColumns() {
    try {
      localStorage.setItem(COLUMNS_KEY, JSON.stringify(
        columnBoxes().filter((box) => box.checked).map((box) => box.value)));
    } catch { /* navegador sem armazenamento: usa o padrão */ }
  }

  function prepareReportForm() {
    const boxes = columnBoxes();
    try {
      const saved = JSON.parse(localStorage.getItem(COLUMNS_KEY) || 'null');
      if (Array.isArray(saved) && boxes.some((box) => saved.includes(box.value))) {
        boxes.forEach((box) => { box.checked = saved.includes(box.value); });
      }
    } catch { /* valor inválido: mantém o padrão */ }
    document.querySelectorAll('[data-sc-options]').forEach(updateCount);
  }

  const plain = (text) => text.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();

  document.addEventListener('input', (event) => {
    if (!event.target.matches('[data-sc-option-search]')) return;
    const term = plain(event.target.value.trim());
    event.target.closest('[data-sc-options]').querySelectorAll('.sc-option-list label').forEach((label) => {
      label.hidden = !plain(label.textContent).includes(term);
    });
  });

  document.addEventListener('keydown', (event) => {
    // Enter na busca da lista não deve abrir o relatório.
    if (event.key === 'Enter' && event.target.matches?.('[data-sc-option-search]')) event.preventDefault();
  });

  document.addEventListener('change', (event) => {
    const group = event.target.closest('[data-sc-options]');
    if (!group || event.target.type !== 'checkbox') return;
    updateCount(group);
    if (event.target.name === 'col') saveColumns();
  });

  document.addEventListener('submit', (event) => {
    const form = event.target.closest('[data-sc-report]');
    if (!form) return;
    const missing = event.submitter?.value === 'detalhado' && !columnBoxes(form).some((box) => box.checked);
    form.querySelector('[data-sc-report-error]').hidden = !missing;
    if (missing) event.preventDefault();
  });

  document.addEventListener('click', (event) => {
    const reset = event.target.closest('[data-sc-clear], [data-sc-default-columns]');
    if (!reset) return;
    const group = reset.closest('[data-sc-options]');
    const toDefault = reset.matches('[data-sc-default-columns]');
    group.querySelectorAll('input[type="checkbox"]').forEach((box) => {
      box.checked = toDefault && 'default' in box.dataset;
    });
    updateCount(group);
    if (toDefault) saveColumns();
  });

  prepareReportForm();
  document.addEventListener('htmx:afterSwap', prepareReportForm);

  document.addEventListener('click', (event) => {
    if (event.target.closest('[data-sc-print]')) {
      window.print();
      return;
    }
    // O HTMX busca o dia (e cancela a navegação); aqui só abrimos o modal.
    if (!event.target.closest('.sc-cell-link')) return;
    const modal = document.getElementById(MODAL_ID);
    if (!modal || !window.bootstrap || !window.htmx) return;
    document.getElementById(BODY_ID).replaceChildren(loadingMessage());
    window.bootstrap.Modal.getOrCreateInstance(modal).show();
  }, true);

  // Em caso de falha, tira o "carregando" e deixa só a mensagem de erro do htmx-setup.
  ['htmx:responseError', 'htmx:sendError'].forEach((name) => {
    document.addEventListener(name, () => {
      document.querySelector(`#${BODY_ID} > p[role="status"]`)?.remove();
    });
  });
})();
