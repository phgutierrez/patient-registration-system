# Atualização para a versão 3.2.0

Corrige a sincronização entre computadores, acelera o Controle de Cirurgias, acrescenta opções ao
relatório e faz a página acompanhar o Tab.

- **Atualize todas as estações.** Uma estação antiga continua enviando solicitações incompletas e
  continua sem ler as dos outros.
- Não refaça o pareamento, não apague dados locais e não digite solicitações de novo.
- Não há mudança no `.env` nem dependências novas. As tabelas novas são criadas sozinhas.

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
2. Atualize o código: `git pull`, ou baixe o ZIP da versão 3.2.0 em uma pasta nova.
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
3. Faça backup da pasta compartilhada: o EXE, `_internal`, `build_manifest.json`, os BATs e
   **uma cópia de `_shared_data`**.
4. Na pasta compartilhada, **substitua** nesta ordem:
   1. `PatientRegistration.exe`;
   2. a pasta `_internal` **inteira** (apague a antiga e copie a nova);
   3. `Iniciar_Sistema_Rede.bat` e `Iniciar_Sistema_Copia_Manual.bat`;
   4. `launcher_network.ps1` e `LEIA-ME_ACESSO_REDE.txt`;
   5. **por último**, `build_manifest.json`.
5. Em uma estação de teste, clique em **Encerrar sistema** e abra de novo pelo
   `Iniciar_Sistema_Rede.bat`. O launcher copia a versão 3.2.0 sozinho.
6. Repita em **todas** as estações, principalmente nas que têm solicitações que não aparecem nas
   outras. Cada computador reenvia o que criou quando abre a versão nova com a rede acessível.
7. Faça a [validação](#validação-após-atualizar).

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
   - sem Git: copie os arquivos da v3.2.0 por cima, **exceto** `.env`, `instance`, `logs`
     e `.venv`. Inclua a pasta `src` inteira. Os arquivos removidos nesta versão podem
     continuar na instalação sem efeito.
4. **Não é preciso** rodar `pip install`.
5. Inicie de novo com `run_local.bat` ou `run_network.bat`.
6. No modo LAN, as outras máquinas só precisam recarregar a página (Ctrl+F5).

---

## Validação após atualizar

1. Em **Histórico Sync** (administrador), confira se aparece "Sincronização funcionando" e se os
   outros computadores estão "Em dia".
2. Crie uma solicitação de **teste** em um computador. Ela deve aparecer em **Pendências → Todas**
   no outro em alguns segundos. Depois, exclua-a.
3. Confira se as solicitações antigas que faltavam chegaram.
4. Abra **Controle de Cirurgias** e aguarde a primeira carga. Feche o sistema, abra de novo e
   confira se os dados aparecem na hora. Anote a linha "Última carga" se ainda estiver lento.
5. Em **Relatórios para impressão**, escolha colunas e filtros e gere o detalhado.
6. Em uma solicitação nova, percorra os campos com Tab.

## Se a sincronização ainda mostrar problema

| Histórico Sync mostra | O que fazer |
| --- | --- |
| Não foi possível acessar a pasta compartilhada | Verifique a rede e se a pasta abre no Windows |
| As alterações deste computador não estão sendo enviadas | Peça à TI permissão de **gravação** em `_shared_data` para o usuário do Windows |
| A solicitação chegou sem o paciente | Atualize e abra o sistema no computador que a criou |
| Falta um arquivo, número repetido, fora de sequência ou danificado | Clique em **Reparar sincronização** no computador que mostra o aviso |

## Como voltar para a versão anterior

Restaure o backup do EXE, `_internal` e `build_manifest.json`, ou o código na instalação Python.
O banco continua compatível, mas o erro da sincronização volta. **Não** restaure `_shared_data`.
