# Atualização para a v3.1.1: passo a passo

Esta atualização:
- **não altera o banco de dados** (não há migração);
- **não muda as dependências Python** (`requirements.txt` é o mesmo da v3.1.0);
- não exige recriar o servidor nem parear as estações de novo.

Vale para quem está na v3.0.0 ou posterior. Detalhes em
[RELEASE_NOTES_3.1.1.md](../RELEASE_NOTES_3.1.1.md).

> Os bundles do frontend (`src/static/dist`) já vêm prontos no repositório.
> **Node.js não é necessário.**

---

## Qual versão você usa?

| Como o sistema é aberto | Seção |
|---|---|
| `Iniciar_Sistema_Rede.bat` ou `Iniciar_Sistema_Copia_Manual.bat` na pasta compartilhada | [A. Versão em rede](#a-versão-em-rede-pasta-compartilhada) |
| `PatientRegistration.exe` em uma pasta local, em um único computador | [B. Versão local](#b-versão-local-exe-em-um-computador) |
| `run_local.bat`, `run_network.bat` ou `linux/run_*.sh` (instalação Python) | [C. Instalação Python](#c-instalação-python-local-ou-servidor-lan) |

---

## 0. Gerar o executável (uma vez, no computador de build)

Necessário para as seções A e B.

1. **Se alguém já abriu o EXE direto de `dist\Sistema32bits\PatientRegistration\`**, copie
   antes `instance\` e `.env` dessa pasta para um local seguro.
2. Atualize o código: `git pull`, ou baixe o ZIP da versão 3.1.1 em uma pasta nova.
   - Se o `git pull` reclamar de arquivos em `.venv32`, apague a pasta `.venv32`
     (é só o ambiente de build; o BAT a recria) e repita.
   - Se reclamar de arquivos em `frontend\lib`, mova essa pasta para fora e repita.
3. Execute `build_exe_32bits.bat`. Se o ambiente `.venv32` antigo for recusado, o BAT o
   renomeia e cria outro (precisa de internet para baixar os pacotes).
4. Veja no final da tela o caminho do EXE. Normalmente é
   `dist\Sistema32bits\PatientRegistration\`. Se a pasta anterior tinha dados, o novo
   build fica em `dist\Sistema32bits_novo_<data>\` e a antiga permanece intacta.
5. Anote a linha `[INFO] EXE: Nível de otimização do Python: ...`.
6. Opcional: copie `build\constraints-win32.txt` para
   `build_support\constraints-win32.txt` para repetir as mesmas versões nos próximos builds.

---

## A. Versão em rede (pasta compartilhada)

**Não mexa em:** `_shared_data`, `.env`, `instance`, `logs`, `backup`,
`migration_backup`, `protected_pdfs`.

1. Gere o executável (seção 0).
2. Avise os usuários e evite novas aberturas durante a publicação.
3. Faça backup da pasta compartilhada: pelo menos o EXE, `_internal`,
   `build_manifest.json` e os BATs.
4. Na pasta compartilhada, **substitua** nesta ordem:
   1. `PatientRegistration.exe`;
   2. a pasta `_internal` **inteira** (apague a antiga e copie a nova);
   3. `Iniciar_Sistema_Rede.bat` e `Iniciar_Sistema_Copia_Manual.bat`;
   4. `launcher_network.ps1` e `LEIA-ME_ACESSO_REDE.txt`;
   5. **por último**, `build_manifest.json`.
5. Em uma estação de teste, clique em **Encerrar sistema** e abra de novo pelo
   `Iniciar_Sistema_Rede.bat`. O launcher copia a versão 3.1.1 sozinho.
6. Faça a [validação](#validação-após-atualizar) e libere as demais estações.

## B. Versão local (EXE em um computador)

**Não mexa em:** `.env`, `instance\` (banco `prontuario.db`), `logs\`.

1. Gere o executável (seção 0).
2. Clique em **Encerrar sistema**.
3. Faça backup da pasta, ou pelo menos de `instance\` e `.env`.
4. Substitua `PatientRegistration.exe`, a pasta `_internal` **inteira** e
   `build_manifest.json`. Se usa os BATs, substitua-os também.
5. Abra o sistema e faça a [validação](#validação-após-atualizar).

## C. Instalação Python (local ou servidor LAN)

**Não** execute `setup_windows.bat` de novo e não apague `.env` nem `instance`.

1. Pare o sistema.
2. Backup: copie `.env` e `instance\prontuario.db`.
3. Atualize o código:
   - com Git: `git pull`;
   - sem Git: copie os arquivos da v3.1.1 por cima, **exceto** `.env`, `instance`, `logs`
     e `.venv`. Inclua a pasta `src` inteira. Os arquivos removidos nesta versão podem
     continuar na instalação sem efeito.
4. **Não é preciso** rodar `pip install`.
5. Inicie de novo com `run_local.bat` ou `run_network.bat`.
6. No modo LAN, as outras máquinas só precisam recarregar a página (Ctrl+F5).

---

## Validação após atualizar

1. Abra o sistema e entre com um usuário. Confira Início, Pacientes e Pendências.
2. Abra a **Agenda**; troque semana/mês e use **atualizar** (administrador).
3. Crie uma solicitação de **teste**, confira o PDF (e o de hemocomponente, se marcado),
   baixe e depois exclua a solicitação.
4. Abra uma solicitação **antiga** e confira se o PDF continua sendo gerado.
5. Em **Solicitar agendamento**, confira a prévia. Envie somente se for um agendamento
   real ou se o sistema estiver apontando para um formulário de teste.
6. Em **Pacientes do dia** e **Controle de Cirurgias**, confira a leitura do Access.
7. Em **Configurações**, use **Testar conexão** e o seletor de arquivo do Access.
8. Na rede: confira o indicador de sincronização e veja se uma alteração feita em uma
   estação aparece em outra.
9. Clique em **Encerrar sistema** e confira se o `PatientRegistration.exe` saiu do
   Gerenciador de Tarefas.

## Como voltar para a versão anterior

Como o banco não muda, basta restaurar o backup: EXE, `_internal` e
`build_manifest.json`, ou o código no caso da instalação Python.
