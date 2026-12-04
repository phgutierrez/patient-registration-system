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
