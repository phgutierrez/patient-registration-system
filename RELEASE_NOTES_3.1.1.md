# Notas de versão — 3.1.1 (dezembro de 2026)

Manutenção: desempenho, limpeza interna e build mais seguro. **Sem funções novas e sem
mudança de telas.**

## Para os usuários

- **Abrir o sistema ficou mais rápido** em bases com muitas solicitações.
- **A agenda não trava mais** enquanto o Google Agenda demora a responder: os dados já
  carregados aparecem na hora e a atualização continua em segundo plano.

## Técnico

- Sem migração de banco, sem novas dependências e sem mudança no `.env`, nas URLs ou no
  formato da sincronização.
- Inicialização: a migração de snapshots e o baseline de sincronização deixam de carregar
  todas as solicitações a cada abertura.
- `forms_mapping.json` e o HTML de diagnóstico do Forms passam a ser gravados em
  `instance\` junto aos dados (no EXE iam para dentro de `_internal`).
- Erros ao verificar ou excluir paciente passam a ir para o log (apenas o tipo do erro).
- Fluxo de confirmação do agendamento movido para `src/services/scheduling_service.py` e
  diagnóstico do Forms para `src/routes/surgery_debug.py`.
- Versão em um só lugar (`src/version.py`); itens de OPME em `src/opme.py`.
- Removidos arquivos sem uso: `src/models.py`, `src/utils.py`, `src/templates/base`,
  `src/static/css/styles.css`, `src/database/schema.sql`, `src/update_db.py`, a classe
  `UserRegistrationForm` e os 2 arquivos de `.venv32` que estavam no Git.

## Build

- **O build não apaga mais uma saída com dados.** Se
  `dist\Sistema32bits\PatientRegistration\` contiver `.env`, `instance`, `logs`,
  `_shared_data` ou arquivos de banco, o novo executável é gerado em
  `dist\Sistema32bits_novo_<data>\` e a pasta antiga é preservada.
- O EXE passa a ter informações de versão nas propriedades do arquivo.
- `build\constraints-win32.txt` registra as versões usadas no build. Copiado para
  `build_support\constraints-win32.txt`, fixa essas versões nos builds seguintes.
- São mantidas só as 3 últimas pastas de trabalho em `build\pyinstaller32\runs`.
- Os fontes `frontend/lib` passaram a ser versionados.

## Limitações

- Testado em Linux com dados sintéticos. **O executável Windows desta versão ainda não foi
  gerado nem validado**; faltam também Access real, pasta de rede e impressão.
